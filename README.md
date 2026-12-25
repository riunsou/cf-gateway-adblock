# Cloudflare Gateway Adblock Sync

使用独立的同步脚本与清理脚本，以及各自独立的 GitHub Actions workflow，将多个上游域名黑名单合并去重后，同步为 Cloudflare Gateway 的域名列表与一条拦截策略。

- 合并来源：`Hagezi Pro` + `anti-AD`
- Gateway 策略：`Gateway Adblock`（优先级 `10000`）
- Gateway 列表：默认 `adblock_0001`、`adblock_0002` …（前缀由 `SYNC_LIST_PREFIX` 自定义，4 位补零）
- 去重后单池管理：所有来源共用一个分片列表池，避免重复域名占用多份配额
- 默认按版本头判断是否需要同步，未变化时跳过全量下载与差异计算

## 文件说明

| 文件                                      | 作用                                         |
| --------------------------------------- | ------------------------------------------ |
| `sync_adblock.py`                       | 同步脚本：下载合并去重、版本判定、差异更新、孤儿分片清理               |
| `cleanup_adblock.py`                    | 清理脚本：校验确认短语后删除本脚本管理的策略与列表                  |
| `sources.yml`                           | 上游域名黑名单配置（源名称、主地址与备用地址），无需修改脚本即可增删来源       |
| `.github/workflows/sync_adblock.yml`    | 同步 workflow（`Sync Adblock`），定时与手动触发        |
| `.github/workflows/cleanup_adblock.yml` | 清理 workflow（`Cleanup Adblock`），仅手动触发并需确认短语 |
| `requirements.txt`                      | 固定 Python 依赖版本（直接依赖与传递依赖全部锁定）              |
| `README.md`                             | 本使用说明                                      |

## 前置条件

1. Cloudflare 账号与 API Token：
   - 权限：`Zero Trust Edit`（API 文档中称 `Zero Trust Write`，需具备 Gateway 列表与规则编辑权限）
   - 同时准备 Account ID
2. GitHub 仓库中启用 Actions，并配置文件 Secrets（见下文）。
3. 注意 Cloudflare Gateway 列表配额（以 Cloudflare 当前账号实际配额为准）：
   - 单个列表条目数：标准版通常 `1,000`，企业版通常 `5,000`
   - 账号列表数量：文档默认为 `100`
   - 当前上游合并去重后约 `291,391` 个域名：
     - `SYNC_CHUNK_SIZE=1000` → 约 `292` 个分片列表
     - `SYNC_CHUNK_SIZE=5000` → 约 `65` 个分片列表
   - 若账号列表数配额为 100，需将 `SYNC_CHUNK_SIZE` 调整为 `5000`（并确认账号支持单列表 5000 条），或向 Cloudflare 申请提升列表配额。

## 获取 Cloudflare 凭据的详细步骤

### 1. 获取 `CF_ACCOUNT_ID`（Account ID）

1. 登录 Cloudflare Dashboard：<https://dash.cloudflare.com>。
2. 若账号有多个，先在左上角账户切换器中选中要使用的账号。
3. 打开左侧菜单的 **Manage Account（管理账户）→ Account Home（账户主页）**；若界面为旧版，可进入 **Workers & Pages** 或任意域名的 Overview 页面。
4. 在页面右侧栏找到 **Account ID**，点击复制图标（通常为 32 位十六进制字符串）。
   - 也可直接查看浏览器地址栏：`https://dash.cloudflare.com/<32位账号ID>/...`，斜杠后第一段即为 Account ID。
   - 或用 API 获取：`curl -H "Authorization: Bearer <API_TOKEN>" https://api.cloudflare.com/client/v4/accounts`，返回结果中对应账号的 `id` 字段。
5. 将该值保存为 GitHub Secret `CF_ACCOUNT_ID`（注意不要带空格或换行）。

### 2. 创建 `CF_API_TOKEN`（API Token）

1. 登录后打开 **API Tokens** 页面：<https://dash.cloudflare.com/profile/api-tokens>（路径：右上角头像 → **My Profile / Settings → API Tokens**）。
   - 也可使用账户级令牌：**Manage Account → Account API tokens**（需要超级管理员权限）；本脚本两种令牌均可用，推荐上面的用户令牌路径，操作更通用。
2. 点击 **Create Token**（创建令牌）。
3. 选择 **Start from scratch（从零开始 / 创建自定义令牌）**，不要选仅带 DNS/Workers 权限的模板。
4. 填写令牌名称，例如 `adblock-gateway`。
5. 配置权限（Permissions / Policies）：
   - 选择 **Account（账户）** 策略类别，资源范围选择 **Include → 你的账号**（只授权当前账号）；
   - 权限选择 **Zero Trust → Edit**（API 文档中的 `Zero Trust Write`，包含列表和 Gateway 规则的读取、创建、更新、删除）；
   - 无需 Zone 权限；如页面仍显示旧名称 `Cloudflare One` 或 `Access`，选择其中带 `Edit` 且描述为 Zero Trust / Gateway 资源写权限的项；
   - 可选项：**Token expiration** 建议按需设置（如 1 年）；**Client IP Address Filtering** 如非固定出口 IP 建议留空（GitHub 托管 runner 的出口 IP 不固定）。
6. 点击 **Continue to summary（继续到摘要）**，核对权限为 `Account → Zero Trust → Edit`、资源为你的账号。
7. 点击 **Create Token** 生成令牌，**立即复制**显示的 Token 值（只显示一次，离开页面后无法再次查看）。
8. 将令牌值保存为 GitHub Secret `CF_API_TOKEN`。

### 3. 验证凭据是否可用（可选但推荐）

```bash
# 1) 验证 Token 本身有效（用户令牌用 /user/tokens/verify；账户令牌用 /accounts/<id>/tokens/verify）
curl -sS "https://api.cloudflare.com/client/v4/user/tokens/verify" \
  -H "Authorization: Bearer $CF_API_TOKEN"

# 2) 验证能读取该账号的 Gateway 列表（预期 success=true）
curl -sS "https://api.cloudflare.com/client/v4/accounts/$CF_ACCOUNT_ID/gateway/lists?per_page=1" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

若第 2 条返回 `success: true`，说明 Token 权限与 Account ID 均正确；若返回 `Authentication error` 或 `403`，请检查 Token 权限是否为 `Zero Trust Edit`、Account ID 是否属于同一账号、复制时是否带入了多余空格或换行。

### 4. 写入 GitHub Secrets

进入 GitHub 仓库：**Settings → Secrets and variables → Actions → Secrets → New repository secret**，分别新增：

- `CF_API_TOKEN`：上一步生成的 API Token 值
- `CF_ACCOUNT_ID`：第 1 步获取的 Account ID

> 名称必须与脚本环境变量完全一致（`CF_API_TOKEN`、`CF_ACCOUNT_ID`）；若令牌过期或泄露，在 Cloudflare 重新生成后同步更新此 Secret 即可。

## 仓库配置

进入仓库：`Settings → Secrets and variables → Actions`。

### Secrets（必填，名称与脚本环境变量一致）

| 名称              | 说明                    |
| --------------- | --------------------- |
| `CF_API_TOKEN`  | Cloudflare API Token  |
| `CF_ACCOUNT_ID` | Cloudflare Account ID |

### Variables（可选，未配置或留空时使用脚本默认值）

| 名称                    | 默认值        | 说明                                                           |
| --------------------- | ---------- | ------------------------------------------------------------ |
| `SYNC_TIMEOUT`        | `30`       | 单个 HTTP 请求超时（秒），必须大于 0                                       |
| `SYNC_CONCURRENCY`    | `5`        | 并发 API 请求数，必须大于 0                                            |
| `SYNC_CHUNK_SIZE`     | `1000`     | 每个分片列表的域名数量，范围 `1`–`5000`                                    |
| `SYNC_MAX_LISTS`      | `0`        | 最多允许生成的分片列表数量，`0` 表示不限制；超出时按字典序截断多余域名并输出警告                   |
| `SYNC_LIST_PREFIX`    | `adblock_` | 分片列表名前缀，列表名为 `{前缀}0001`…；不能包含空白，长度 ≤ 46（默认生成 `adblock_0001`） |
| `SYNC_CHECK_VERSIONS` | `true`     | `true` 按上游版本头决定是否同步；`false` 每次运行都同步                          |
| `SYNC_REBUILD`        | `false`    | `true` 时删除现有策略与分片并全量重建（谨慎使用）                                 |

支持布尔写法：`true/false`、`1/0`、`yes/no`、`on/off`。

## 工作流说明

仓库包含两个 workflow，共用 `concurrency: adblock-gateway`，确保同步与清理不会同时执行。

### Sync Adblock（`.github/workflows/sync_adblock.yml`）

- 定时：`cron: '30 3,11,19 * * *'`（UTC 03:30、11:30、19:30，即北京时间 11:30、19:30、次日 03:30）
  - 对应 Hagezi mirror 每天 03:00 / 11:00 / 19:00 UTC 左右的构建
  - 覆盖 anti-AD 每 3 天约 18:30 UTC 的更新
- 手动：`Actions → Sync Adblock → Run workflow`（无输入项）
- Runner：`ubuntu-latest`，Python `3.14`；超时 `30` 分钟
- job：`Sync Adblock`，步骤为 checkout → setup-python → `pip install -r requirements.txt` → `python -u sync_adblock.py`
- 环境变量：`CF_API_TOKEN`、`CF_ACCOUNT_ID` 以及全部 `SYNC_*` Variables（见上表）
- 安装依赖：`python -m pip install -r requirements.txt`（版本全部锁定）

> GitHub 定时任务使用 UTC 时间，且高负载时可能延迟；workflow 必须位于默认分支。  
> 需要手动全量重建时，临时将仓库变量 `SYNC_REBUILD` 设为 `true`，手动触发一次 Sync Adblock 后再改回 `false`。

### Cleanup Adblock（`.github/workflows/cleanup_adblock.yml`）

仅手动触发，表单只有 `confirm` 一个输入：

1. 进入仓库 **Actions → Cleanup Adblock → Run workflow**。
2. `confirm` 输入 `DELETE_ADBLOCK`（区分大小写）。
3. 点击 **Run workflow**，job `Cleanup Adblock` 运行 `python -u cleanup_adblock.py`。

执行内容与安全约束：

- 先删除策略 `Gateway Adblock`，再删除前缀 `SYNC_LIST_PREFIX`（默认 `adblock_`）匹配的全部分片列表；不会触碰其它自定义策略或列表
- 若删除策略失败，列表通常也会因仍被引用而删除失败，脚本最终返回退出码 `1` 并输出失败原因
- `CLEANUP_CONFIRM` 未设置或不是 `DELETE_ADBLOCK` 时，脚本在调用任何 Cloudflare API 前即报错退出
- 清理 workflow 只传递 `CF_API_TOKEN`、`CF_ACCOUNT_ID`、`SYNC_LIST_PREFIX`、`CLEANUP_CONFIRM` 四项环境变量，其余使用脚本默认值（超时 30 秒、并发 5）
- 与同步 workflow 共用并发组 `adblock-gateway`，不会与正在进行的同步并发
- 清理完成后 DNS 防护会失效，直到下一次同步（手动运行 `Sync Adblock` 或等待定时任务）重新创建策略与分片
- 本地也可执行：`CLEANUP_CONFIRM=DELETE_ADBLOCK python cleanup_adblock.py`

## 上游数据源

上游配置位于仓库根目录的 `sources.yml`（与 `sync_adblock.py` 同目录），当前默认包含 Hagezi 与 anti-AD：

| 名称（策略描述中的标识） | 地址（按顺序尝试，首个可用即停止）                                                                                                                                                                                                                                                                                                                                                           | 更新频率                              |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------- |
| `Hagezi Pro` | 1. `https://hagezi-mirror.dnsbunker.org/wildcard/pro-onlydomains.txt`<br />2. `https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/pro-onlydomains.txt`<br />3. `https://gitlab.com/hagezi/mirror/-/raw/main/dns-blocklists/wildcard/pro-onlydomains.txt`<br />4. `https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/wildcard/pro-onlydomains.txt` | 每天多次（约 03:00 / 11:00 / 19:00 UTC） |
| `anti-AD`    | 1. `https://anti-ad.net/domains.txt`<br />2. `https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master/anti-ad-domains.txt`<br />3. `https://cdn.jsdelivr.net/gh/privacy-protection-tools/anti-AD@master/anti-ad-domains.txt`<br />4. `https://fastly.jsdelivr.net/gh/privacy-protection-tools/anti-AD@master/anti-ad-domains.txt`                         | 约每 3 天一次                          |

### 源格式要求与修改方式

`sources.yml` 结构：

```yaml
sources:
  - name: Hagezi Pro
    urls:
      - https://hagezi-mirror.dnsbunker.org/wildcard/pro-onlydomains.txt
      - https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/pro-onlydomains.txt
  - name: anti-AD
    urls:
      - https://anti-ad.net/domains.txt
      - https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master/anti-ad-domains.txt
```

- `sources`：非空列表，至少保留一个来源
- `name`：非空且全局唯一，不能包含 `;` 或 `=`（用于策略描述中的版本映射），会写入策略描述与日志
- `urls`：非空列表，仅支持 `http://` 或 `https://` 地址，按顺序回退尝试
- 修改 `sources.yml` 后无需改脚本；脚本启动时会校验配置，YAML 语法错误、字段缺失、重复名称或非法 URL 都会报中文错误并退出 1
- 文件从 `sync_adblock.py` 所在目录读取，请保持两者同目录；新增/删除来源后建议先手动触发一次 workflow 验证
- 放开列表内容要求：每行一个根域名，支持 `#` 注释行
- 版本头支持 `# Version: X`（Hagezi）与 `#VER=X`（anti-AD）  
  |  |  |  |  
  | --- | --- | --- |
- 不支持 AdGuard / hosts / dnsmasq 语法（例如 `||example.com^`、`*.example.com`、`0.0.0.0 example.com`）

## 同步逻辑

每次运行流程：

1. 读取环境变量配置与 `sources.yml`，校验来源配置
2. 获取 Gateway 现有 `rules` 与 `lists`
3. 清理孤儿分片：名称以 `SYNC_LIST_PREFIX`（默认 `adblock_`）开头且未被任何策略（含自定义策略）引用的列表会被删除；删除失败会计入退出码
4. 判断是否需要同步：
   - `SYNC_REBUILD=true` → 全量重建
   - `SYNC_CHECK_VERSIONS=false` → 每次同步
   - 否则读取各上游版本头，与 `Gateway Adblock` 策略描述中的版本映射比对
   - 版本未知、策略不存在、优先级不符、任一源版本变化，或 `SYNC_CHUNK_SIZE`/`SYNC_MAX_LISTS` 配置变化 → 需要同步
5. 同步：
   - 并发下载全部上游，解析域名并按并集去重排序
   - 任一源不可用或内容为空 → 立即中止，不修改 Gateway
   - 若 `SYNC_MAX_LISTS > 0` 且唯一域名数超过 `SYNC_MAX_LISTS × SYNC_CHUNK_SIZE`：按字典序保留前 `上限` 个域名，丢弃其余域名并输出 WARNING（含丢弃数量与示例域名）；默认 `0` 不限制，截断会损失被丢弃域名的拦截，建议优先用调整档位/分片/配额避免触发
   - 比较目标集合与 Gateway 现有分片内容，通过 PATCH 增删条目
   - 清理跨分片重复域名（保留首次归属）
   - 目标域名减少时排空并删除多余尾部，分片数收敛到 `ceil(域名数 / SYNC_CHUNK_SIZE)`
   - 新建必要分片；先更新策略引用再删除空分片
   - 写入最新各源版本映射到策略描述

策略描述格式示例：

```
Block domains from Hagezi Pro + anti-AD (292 lists, 291391 domains), Layout: chunk=1000, max_lists=0, Version: Hagezi Pro=2026.1225.0307.08;anti-AD=20261223072444
```

### 多源不同步更新时的行为

- 版本按源独立记录，任意一个源版本变化都会触发一次同步
- 每次同步都会下载全部源并重新取并集，不做跨源增量叠加，因此不会因某源未更新而丢数据
- 某域名仍在任一源中即保持拦截，只有所有源都不再包含时才会被移除
- 策略描述中版本取自本次实际下载的内容；若下载与版本探测之间源发生更新，下次运行会自动收敛

## 本地运行

```bash
# 创建虚拟环境
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1

# 安装锁定依赖
python -m pip install -r requirements.txt

# 配置环境变量
export CF_API_TOKEN="your-api-token"
export CF_ACCOUNT_ID="your-account-id"
# 可选：
# export SYNC_TIMEOUT=30
# export SYNC_CONCURRENCY=5
# export SYNC_CHUNK_SIZE=1000
# export SYNC_CHECK_VERSIONS=true
# export SYNC_REBUILD=false

python sync_adblock.py
echo $?
```

首次运行或 `SYNC_REBUILD=true` 时会创建全部分片与策略，耗时取决于上游下载速度；后续按版本增量更新。


## 退出码与故障排查

| 退出码 | 含义                               |
| --- | -------------------------------- |
| `0` | 同步成功，或上游版本未变化且无清理失败              |
| `1` | 配置错误、上游不可用/为空、API 调用失败、孤儿分片清理失败等 |

常见问题：

| 现象                                              | 排查方向                                                                                                                                                                                                 |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `缺少环境变量: CF_API_TOKEN/CF_ACCOUNT_ID`            | 配置 Secrets 后重新运行；变量名必须与 README 完全一致，且值不能为空或纯空白                                                                                                                                                       |
| `CF_ACCOUNT_ID 应为 32 位十六进制 Account ID`          | 重新复制 Account ID，确认不是 Zone ID 或带有多余字符                                                                                                                                                                 |
| `CF_API_TOKEN 不能包含空白字符`                         | 重新复制 Token，确保没有换行或空格                                                                                                                                                                                 |
| `环境变量 SYNC_* 必须为整数/true 或 false`                | 检查 Repository Variables 的值，留空即可使用默认值                                                                                                                                                                 |
| `sources.yml 存在重复的源名称`、`顶层必须包含非空的 sources 列表` 等 | 检查 `sources.yml` 的 YAML 缩进与字段：`sources` 非空、每项含唯一的 `name` 与非空 `urls`，URL 以 `http://` 或 `https://` 开头                                                                                                  |
| HTTP `401` / `403`                              | 检查 Token 是否有效、是否具备 `Zero Trust: Write` 权限、Account ID 是否正确                                                                                                                                            |
| `列表不存在` / 分片创建失败                                | 检查账号列表数是否达到配额上限；若出现 `2017 Maximum number of lists reached`，清理旧列表/提升配额，或在确认账号单列表条目上限后调大 `SYNC_CHUNK_SIZE`（标准版单列表 1000 条时当前 Hagezi Pro + anti-AD 约 292 个分片；若配额更小可改用 Hagezi Normal + anti-AD 约 254 个分片） |
| `策略表达式长度 ... 超过 ...`                            | 调大 `SYNC_CHUNK_SIZE` 减少分片数；上限 `140000` 字符                                                                                                                                                            |
| 上游版本未变化但没有同步                                    | 确认上游是否升了版本头；需要强制刷新时临时设 `SYNC_REBUILD=true` 或 `SYNC_CHECK_VERSIONS=false`                                                                                                                             |
| 孤儿分片清理失败导致退出 1                                  | 日志会给出失败原因；若列表被其它自定义策略引用会自动保留，不会误删                                                                                                                                                                    |

## 资源命名与清理边界

- 本脚本只管理：
  - 策略：`name == "Gateway Adblock"`
  - 列表：名称以前缀（`SYNC_LIST_PREFIX`，默认 `adblock_`）开头，编号固定 4 位补零，从 `0001` 开始（默认 `adblock_0001`、`adblock_0002` …）
- 不会删除或修改其它自定义策略/列表；如果其它策略引用了本前缀列表，孤儿清理会保留被引用的列表
- 若从旧项目迁移（旧策略名或旧列表前缀不同），需由外部脚本/Action 清理旧资源；本脚本不处理非本命名空间的历史资源
- `SYNC_REBUILD=true` 会删除本脚本自己的策略与全部分片后重建，属于高影响操作，建议仅在手动排障时使用

## 限制与注意事项

- Cloudflare 限制（以官方文档与账号实际配额为准）：
  - Gateway 策略表达式上限 `140,000` 字符（脚本在创建/更新策略前会本地校验）
  - 单列表条目数：标准版 `1,000` / 企业版 `5,000`
  - 账号列表数：默认 `100`
- 调整 `SYNC_CHUNK_SIZE` 时：调大后增量同步会逐步合并分片；调小后脚本检测到旧分片超过新上限会自动全量重建（若 API 未返回分片计数，请手动设 `SYNC_REBUILD=true` 运行一次）
- 版本检测依赖上游更新版本头；若上游修改内容但未变更版本号，脚本不会感知，需手动强制同步
- `SYNC_REBUILD=true` 与上游空内容同时出现时，脚本会直接中止并保留现有状态
- 依赖版本固定在 `requirements.txt`，升级依赖时请修改版本后先手动运行一次 workflow 验证
- 首次上线建议先手动运行一次 `workflow_dispatch`，检查 Cloudflare Zero Trust 中的策略与分片数量、描述版本是否符合预期

## 许可与致谢

原脚本作者：SeriousHoax（MIT License）；本脚本在其思路基础上重构为多源合并、增量同步与单 workflow 部署。
