# FBZ 订阅助手

一个单容器的独立媒体订阅助手，替代 MoviePilot 在 **115 免转存分享入库** 链路里的角色：TMDB 风格排行榜/推荐 + 订阅轮巡搜索 + 推送 FBZ 入库 + 失效检测并原地换链 + 缺集检测自动订阅 + 115 / re0.me 签到 + Telegram / Webhook 通知，全部收在一个进程里。

- 后端：Python 3.12 标准库 HTTP 服务（`ThreadingHTTPServer`）+ SQLite + 自写 5 位 cron 调度，只依赖 `requests`、`httpx`
- 前端：原生 JS 单页 + Apple 极简风 CSS（含深浅色、移动端底部导航），无构建步骤
- 配置全部存在 SQLite 里（Web 页面填写保存），**不需要 .env / 环境变量配置文件**

---

## 一、功能一览

| 模块 | 说明 |
| --- | --- |
| 发现（首页） | TMDB 7 个榜单：热门电影 / 热门剧集 / 正在热映 / 即将上映 / 本周趋势 / 高分电影 / 高分剧集，支持类型筛选、TMDB 搜索、剧集按季订阅 |
| 详情页 | 海报/背景、评分、类型、演职员、相似推荐、季列表；联动显示该片在 FBZ 的挂载状态与换链历史，可在此直接订阅 |
| 订阅 | 订阅清单（在追 / 已暂停）、立即搜索、包含/排除词与分辨率规则、暂停/恢复、删除 |
| 订阅轮巡搜索 | 按订阅关键词阶梯（剧集先 `名称 S02` 再退回 `名称`）搜盘搜 115 → 打分排序 → 预览 → `import-batch` 入库；已入库的自动跳过 |
| 挂载与失效换链 | 巡检以 **FBZ mounts 全量为准**；记录外挂载按 `tmdbid` / 片名反查订阅接管；仅对失效项重搜候选，调 FBZ 原生 `mounts/{mountId}/replace` **原地替换**（mountId 不变、不新建）；挂载从 FBZ 消失则标记已失效 |
| 缺集检测 | TMDB 已播集数 vs FBZ Emby 兼容接口里的单集；已订阅剧集缺集时按需重搜换链；FBZ 库里未订阅但有缺集的剧集自动创建订阅 |
| 每日签到 | 115 枫叶签到（安卓端 Cookie）；re0.me 普通签到（默认开）与赌狗签到（默认关，可能消耗积分），两者独立 |
| 通知 | Telegram Bot + 通用 Webhook（POST JSON：`{title, text, content, timestamp}`） |
| 运行日志 | 搜索 / 巡检 / 缺集 / 签到任务结果与日志，支持清空 |
| 设置 | TMDB Key 与代理、盘搜多地址、FBZ 地址与 Token、匹配规则、cron、通知、签到 Cookie；带连通性探测 |

---

## 二、快速开始

镜像已推送到 Docker Hub：**`jxpajs/fbz-assistant:1.0.0`**（`latest` 同版本，支持 `linux/amd64` 与 `linux/arm64`）。

### 方式 A：docker compose（推荐）

```bash
cd fbz-assistant
docker compose pull
docker compose up -d
# 查看日志
docker compose logs -f
```

### 方式 B：docker run

```bash
docker pull jxpajs/fbz-assistant:1.0.0
docker run -d --name fbz-assistant --restart unless-stopped \
  -p 8899:8899 \
  -e TZ=Asia/Shanghai \
  -v "$(pwd)/data:/data" \
  jxpajs/fbz-assistant:1.0.0
```

> 想本地自己构建镜像也可以：`docker build -t jxpajs/fbz-assistant:1.0.0 .`（Dockerfile 仍在仓库里）。

### 方式 C：本地直接跑（调试用）

```bash
pip install -r requirements.txt
PORT=8899 DATA_DIR=./data python app.py
```

启动后打开 `http://<设备IP>:8899`。

> 容器内访问局域网服务请直接用局域网 IP（如 `http://192.168.10.8:8888`），不要写 `localhost` / `127.0.0.1`。

---

## 三、首次配置步骤

1. 打开页面 → 左下角 **设置**。
2. 填 **TMDB**：`API Key`（themoviedb.org → 设置 → API），需要代理时填 `TMDB 代理`（如 `http://192.168.1.2:7890`）。
3. 填 **盘搜 PanSou**：自建盘搜地址（多个用英文逗号分隔，留空则用默认公开实例）；有 Token 就填。
4. 填 **FBZ**：地址（如 `http://192.168.10.8:8888`）和 API Token（即 `X-Emby-Token`，需要 admin 权限，FBZ 后台 API Token 页面生成）。
5. 点 **连通性探测**：确认 盘搜 / FBZ / TMDB 均可用。
6. 点 **保存设置**。
7. 回到 **首页** 逛榜单订阅，或 **订阅 → 搜索添加** 直接搜片名订阅（剧集进入详情页选季）。
8. 到 **订阅** 点 **立即轮巡搜索**，或等 cron 自动跑；入库结果看 **挂载** 页。
9. 需要签到时在 **设置 → 签到** 填 115 安卓端 Cookie（含 `UID` 字段）与 re0.me Cookie，然后到 **签到** 页点「立即签到」验证。

---

## 四、配置项说明

全部配置项保存在 SQLite `settings` 表，在 Web 设置页填写即可，默认值见 `app.py` 的 `DEFAULT_CONFIG`。

### TMDB
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `tmdb_api_key` | TMDB API Key（v3 auth） | 空 |
| `tmdb_proxy` | TMDB 请求代理（可选） | 空 |
| `tmdb_language` | 语言 | `zh-CN` |

### 盘搜 PanSou
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `pansou_url` | 盘搜地址，可多个逗号分隔，按顺序降级 | 空（用默认实例） |
| `pansou_proxy` / `pansou_token` | 代理 / Bearer Token（可选） | 空 |
| `pansou_timeout` | 请求超时（秒） | `20` |

### FBZ
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `fbz_url` | FBZ 地址 | 空 |
| `fbz_token` | `X-Emby-Token`（admin） | 空 |
| `fbz_library_type` | 目标库：`mixed` 自动区分 / `movie` 电影 / `tv` 剧集 | `mixed` |
| `fbz_nfo_source` | NFO 来源：`cloud` / `local` / `none` | `cloud` |
| `fbz_import_policy` | 多链接重复处理：`keep_best` / `skip_duplicate` / `overwrite` | `keep_best` |
| `fbz_is_adult` | 允许成人内容 | `false` |
| `fbz_auto_probe` | 入库时探测音视频规格（较耗流量） | `true` |

FBZ 只调用 4 个接口：`GET .../mounts`、`POST .../preview-batch`、`POST .../import-batch`、`POST .../mounts/{mountId}/replace`。

### 匹配规则
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `match_strict` | 严格模式：年份不符或资源未标年份直接淘汰 | `true` |
| `include_season` | 剧集关键词带季标记（`名称 S02`，无结果退回 `名称`） | `true` |
| `use_sub_rule` | 启用订阅包含/排除词与分辨率规则 | `true` |
| `max_candidates` | 每个订阅最多尝试几个候选 | `3` |
| `replace_expired` | 失效后自动重搜并原地换链 | `true` |
| `missing_auto_subscribe` | 缺集自动订阅（FBZ 库里未订阅但缺集的剧集） | `true` |
| `missing_auto_fix` | 已订阅缺集时自动重搜换链 | `true` |

打分口径沿用 PanSouFBZ 1.0.6：标题 + TMDB 全部译名匹配；年份 ±1 视为匹配；季标记校验；合集/分辨率/包含排除词加减分；近 120 天新帖加分；同分新帖优先。

### 定时任务（标准 5 位 cron：分 时 日 月 周）
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `cron_search` | 订阅轮巡搜索 | `0 */6 * * *` |
| `cron_check` | 挂载失效巡检 | `*/10 * * * *` |
| `cron_checkin` | 每日签到 | `5 8 * * *` |
| `cron_missing` | 缺集检测 | `0 4 * * *` |

留空表示关闭该定时任务。

### 通知
| 键 | 说明 |
| --- | --- |
| `notify_tg_token` / `notify_tg_chat_id` | Telegram Bot Token 与 Chat ID |
| `notify_webhook_url` | 通用 Webhook，POST JSON `{title, text, content, timestamp}` |
| `notify_proxy` | 通知请求代理（Telegram 需要时填） |

### 签到
| 键 | 说明 | 默认 |
| --- | --- | --- |
| `p115_cookie` | 115 安卓端 Cookie（含 `UID`） | 空 |
| `re0_cookie` | re0.me Cookie | 空 |
| `re0_ua` / `re0_proxy` | re0.me 自定义 UA / 代理（可选） | 空 |
| `re0_normal_enabled` | 定时执行普通签到 | `true` |
| `re0_gambler_enabled` | 定时执行赌狗签到（消耗积分） | `false` |

> 注意：re0.me 站点限制普通签到与赌狗签到每天只能签一种；手动点「立即赌狗签到」前请确认接受积分消耗。

---

## 五、工作流程

```
TMDB 榜单/搜索 ──▶ 订阅 ──▶ 盘搜搜 115 ──▶ 打分排序 ──▶ FBZ preview-batch ──▶ import-batch 入库
                                   ▲
FBZ mounts 全量巡检（cron_check）──┤ 失效 ──▶ 盘搜重搜 ──▶ FBZ mounts/{mountId}/replace 原地换链
FBZ Emby 单集 vs TMDB 已播（cron_missing）──▶ 缺集 ──▶ 自动订阅 / 重搜 replace
```

- **挂载已存在**：预览返回 `alreadyMounted` 时不重复导入，只登记记录。
- **换链**：replace 成功后 FBZ 侧 `shareCode` 会变；本轮已处理的记录不会被「挂载已不存在」收尾误伤（`touched_keys`）。
- **未纳管挂载**：正常的不动；只有已失效的才会尝试重搜并 replace。

---

## 六、数据与备份

- `./data/data.db`：SQLite，包含设置、订阅、挂载记录、换链历史、签到记录、任务日志、缓存
- `./data/images/`：TMDB 图片本地缓存（可删）

备份只需保留 `data/data.db`。

---

## 七、目录结构

```
fbz-assistant/
├── app.py                 # HTTP 服务 + 任务 + cron 调度 + API 路由
├── core.py                # 盘搜 / FBZ / TMDB 客户端、打分匹配、115 & re0 签到
├── db.py                  # SQLite 存储层
├── static/
│   ├── index.html
│   ├── style.css          # Apple 极简风（自动深浅色）
│   └── app.js             # 单页前端（hash 路由）
├── tests/test_core.py     # unittest + 本地 Mock HTTP 集成测试
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

---

## 八、测试

```bash
python -m unittest tests.test_core -v
```

覆盖：cron 匹配、关键词阶梯、候选打分（年份/季/包含排除词/分辨率）、displayPath 解析、失效判定、SQLite 增删改查、Mock FBZ/盘搜下的「入库 → 失效 → replace 不新建」、未纳管接管不误替换、挂载消失判定、缺集检测与自动订阅、HTTP API 冒烟。

---

## 九、常见问题

- **首页提示未配置 TMDB API Key**：去设置填 Key 并保存。
- **盘搜搜索失败（403/404/504）**：公开盘搜实例不稳定，请在设置里填自建盘搜地址。
- **FBZ Emby 缺集接口不通**：缺集检测走 FBZ 的 Emby 兼容只读接口（先试 `/emby/Items`，404 再试 `/Items`），依赖 `ProviderIds.Tmdb`、`Shows/{id}/Episodes`。如果你的 FBZ 版本路径不同，改 `core.py` → `FbzClient._emby_get` 的 prefix 即可，其余模块不需要动。
- **容器时区**：镜像已装 tzdata 并设 `TZ=Asia/Shanghai`，cron 按北京时间触发。
