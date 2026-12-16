# GeneMedi 多渠道发布器

把来自 agent、编辑或其他系统的已审核成稿投放到官网 Blog、微信公众号和公司 LinkedIn Newsletter。每个目标独立记录草稿、公开链接、平台处理中或待人工发刊状态。历史 PDF 工作流的入口、部署方式和数据说明见 [旧工作台手册](README.legacy.md)。

## 接入

其他项目的 agent 可按[跨项目接入说明](docs/publisher-agent-quickstart.md)安装 skill、配置 API，并用同一份清单预览 Blog、公众号和 LinkedIn。

使用 Python 3.11 及以上版本。在本仓库运行以下命令安装 CLI。已安装 CLI 的机器仅需设置服务地址和 token。

~~~bash
python -m pip install .
export PUBLISHER_URL=https://publisher.lab.genemedi.cn
# PUBLISHER_TOKEN 由服务负责人提供
publisher channels --json
~~~

将以下内容保存为 publication.json，并在同目录准备 article.md。命令默认输出 JSON。

~~~json
{
  "content_id": "research/brief-1",
  "revision": "1",
  "variants": {"en": {"title": "Research brief", "body_file": "article.md"}},
  "targets": [{"id":"site","channel":"blog","account":"genemedi","variant":"en","action":"draft"}]
}
~~~

~~~bash
publisher preview publication.json
publisher submit publication.json --idempotency-key research-brief-1-draft --wait 60
publisher status PUB_ID
~~~

复用 content_id、revision 和成稿，把 action 改为 publish、使用新的请求 key，可以将已核验草稿公开。后续改稿增加 revision。相同请求重提返回原任务。另一套生成系统可以直接携带 Bearer token 调用 HTTP API。[OpenAPI 契约](publisher/openapi.json) · [Agent skill](skills/genemedi-publisher/SKILL.md)

| 渠道 | 目标和结果 |
| --- | --- |
| Blog | `blog/genemedi`（GeneMedi 官网）与 `blog/tarmart`（TarMart 五语站 `www.tarmart.net`），按语言建草稿或公开，均走 Drupal JSON:API。回传 Drupal UUID；公开稿附核验后的官网 URL。TarMart 可选在 variant 中传入 `target_id`（如 `GM-T32060`）和 `slug`。 |
| 公众号 | AAV、免疫客、TarMart、CGT纵深、GeneMedi 的账号标识分别为 `aav`、`immune`、`tarmart`、`cgt`、`genemedi`，支持 `draft`（草稿）、`publish`（`freepublish` 发表拿链接、不进主页）和 `mass`（群发进公众号主页并推送粉丝，认证订阅号每号每日 1 次，默认推荐）。指定 `cover_file` 或 `cover_asset_id`。提交后凭 `publish_id` 自动续查至完成。 |
| LinkedIn | `linkedin/genemedi` 为公司 Newsletter 原生长文（`en` 语言、`publish` 动作、`assisted` 模式）。提供英文 Blog 的 `source_url` 或 `source_url_from`，`awaiting_action` 后运行 `publisher handoff PUB_ID --target TARGET --output issue.html`，发刊后登记实际链接、栏目及核对人。 |
| LinkedIn 短帖 | 本地已有 `linkedin_post/genemedi` 适配器。使用前通过 `publisher channels --json` 确认服务已列出并配置该目标。它通过 LinkedIn Posts API 发布 Genemedi Biotech 公司主页外链卡片短帖（`publish` 动作、`api` 模式）。文案取 variant 的 `digest`（上限 3000 字），外链卡片使用 `title` 与 `source_url` 或 `source_url_from`。worker 校验公司主页身份，保存帖子 URN 并回读署名、正文、外链和发表状态，返回原帖链接。已发表短帖的修订目前在主页办理。 |
| Facebook | `facebook/genemedi` 发布 Genemedi 主页链接帖，操作为 `publish`。文案取 variant 的 `digest`，原文地址用 `source_url` 或 `source_url_from`。预览后按授权提交。worker 校验主页身份，保存帖子 ID 并回读署名、正文、发表状态和原帖链接。已发表链接帖的修订目前在主页办理。 |
| Tumblr | `tumblr/genemedi` 绑定博客 `melissazhang`。标题、摘要和原文链接组成一条原生链接帖。支持 `draft` 和 `publish`，同篇草稿转正时保留 Tumblr 帖子 ID。回读校验博客、正文和状态，发表后返回原帖链接。 |
| 微博 | `weibo/genemedi` 使用中文 variant 的 `digest` 和中文 Blog 原文链接发布短帖（API 模式下可选附带封面图）。未配置 `WEIBO_CREDENTIALS_FILE` 时为 `assisted` 交稿模式；配置微博开放平台凭据（且绑定安全域名）后自动切为 `api` 模式，通过 `statuses/share` 直发并回读校验返回原帖链接（文案不可含 `#话题#`）。 |
| 小红书 | `xiaohongshu/genemedi` 生成图文笔记交稿，封面排在首位，其余图片按正文顺序导出。预览可先于账号绑定；提交需配置已核实的小红书号。编辑使用[创作服务平台](https://creator.xiaohongshu.com/)核对并发表，登记原生笔记链接、小红书号和核对人。 |
| 知乎 | `zhihu/genemedi` 使用中文 variant 的标题、全文、配图和中文 Blog 原文链接生成文章交稿，可在知乎编辑器中排版并确认发表。 |
| Qiita | `qiita/genemedi` 通过 Qiita API v2 发布日文/技术长文（`draft` 对应限定公开、`publish` 对应公开，支持同篇草稿转正与改稿 `PATCH`）。可选在 variant 中指定 1–5 个 `tags` 和 `source_url` / `source_url_from`，正文图片自动上传至 OSS，写入后回读校验并返回公开链接。 |
| Pinterest | `pinterest/genemedi` 对应 Genemedi（@xiaoyanzhang490）。目标指定 `board` 和 `source_url` 或 `source_url_from`，成稿提供 `title`、`digest` 和封面。按服务实际声明的模式使用：人工交稿可用 `handoff` 导出图片和文案；API Trial 使用 `trial`，只对创建者可见，状态为 `trial_created`；Standard 获批并配置后使用 `publish`。API 写入后回读 Pin 和目标画板。 |

微博和知乎均使用 `publish` 动作，支持 `source_url` 或 `source_url_from`。提交后状态为 `awaiting_action`，用同一条 `publisher handoff` 命令导出 HTML。运营核对公司账号、稿件和适用的 AI 内容标识，发表后打开原生链接核对正文，再用 `receipt` 登记 `url` 和 `verified_by`。同一篇内容的修订稿指向已登记的原帖。两个渠道的 `mode: assisted` 表示可准备交稿，平台账号写权限需另外核验。

正文可交 Markdown 或 HTML，指定 format。CLI 可读每个 variant 的 body_file，正文图片相对正文文件目录，cover_file 相对清单目录；也可使用 HTTPS 图片。客户端上传后转成不可变的 asset_id。直接调用 API 时用 POST /v1/assets 上传原始图片字节或提交包含 url 的 JSON，然后用返回的 asset_id 作为正文 img 的 src 或 Markdown 图片地址。预览中的素材路径从同一服务携带 token 获取。

公众号阅读原文可省略、直接指定 source_url，或通过 source_url_from 引用同一请求的 Blog 公开目标。通知按需设置 notify 为 ["feishu"]。失败可按目标重试，结果不明时先在渠道后台核对。若已核实上次写入没有发生，receipt 可登记 outcome 为 not_written、verified_by 和 evidence，再显式重试。CLI 的 --wait 仅等待给定秒数，结束后以 targets 中的逐项状态为准。

业务线有固定署名或页尾时，服务可通过 PUBLISHER_PROFILES 指向 JSON 配置，例如 `{"immune-default":{"channel":"wechat","account":"immune","author":"免疫客","footer_html":"<p>免疫客编辑部</p>"}}`。目标显式指定 profile 后才会应用。页尾中的图片同样引用已上传的 asset_id；排版和署名随该次提交冻结。

## 部署与迁移

[生产部署与无外发验收记录](docs/deployments/2026-11-23-publisher.md)

新服务拥有独立的数据目录、环境配置和 worker。安装服务器版本并从工作目录启动 API 与 worker。

~~~bash
python3.11 -m venv /opt/gm-publisher/venv
/opt/gm-publisher/venv/bin/python -m pip install '.[server]'
~~~

在 Linux 创建 gm-publisher 服务账号，将 [环境样例](deploy/publisher/env.example) 填入 /etc/gm-publisher.env（仅服务管理者可读）。安装并启动 [API 单元](deploy/publisher/gm-publisher-api.service) 和 [worker 单元](deploy/publisher/gm-publisher-worker.service)。API 监听本机 8012，用已配置 DNS 的域名和 HTTPS 反向代理对外提供服务。[Caddy 配置样例](deploy/publisher/Caddyfile.example)

生产部署使用独立域名 publisher.lab.genemedi.cn。公网 Nginx 终止 TLS，只代理健康检查和 v1 API。API 与 worker 位于现有文章主机，独立使用 /var/lib/gm-publisher，微信账号沿用旧服务的固定出口和 token 缓存。当前部署通过 systemd drop-in 使用文章服务账号 gmapp。公网网关与应用主机之间使用仅监听回环地址的专用转发；更新后可先从网关回环地址核验健康，再平滑 reload Nginx。[公网入口配置](deploy/publisher/public-nginx.conf) · [连接服务](deploy/publisher/gm-publisher-ingress.service)

已配置本机客户端的 agent 可执行以下无发文检查。

~~~bash
source ~/.config/genemedi-publisher/client.env
publisher channels --json
~~~

本机调试可在两个终端设置相同的 PUBLISHER_TOKEN、PUBLISHER_DATA_DIR，然后分别运行以下命令。服务从进程环境读取配置。/healthz 用于探活，/v1/channels 报告账号配置；真实写权限在渠道联调时验收。

~~~bash
gunicorn --bind 127.0.0.1:8012 'publisher.api:create_app()'
publisher-worker
~~~

将 [仓库 skill](skills/genemedi-publisher/SKILL.md) 所在目录放入调用方的 skills 目录。安装包也附带同一份 skill，位于 Python 环境的 share/genemedi-publisher/skills 下。Python 客户端和 API 使用同一个 token，平台密钥配置在服务器。正文图发布到 OSS/CDN，公众号素材按账号隔离缓存。

### 切换旧任务

1. 将新内容生产者切到发布器。盘点旧发布记录、定时任务、结果待核与暂缓任务。双系统并存时为每个历史内容及公众号账号指定唯一写入方；保留旧微信固定出口和相应账号的持久 token 缓存。
   从 SQLite 备份生成逐项盘点清单可运行 `python scripts/inventory_legacy_publications.py --main-db MAIN_BACKUP --editorial-db EDITORIAL_BACKUP > inventory.json`。编辑库缺失时省略第二个参数，报告会标明未盘点。
2. 准备切换时，在旧服务环境配置 LEGACY_PDF_INTAKE=paused 并重载，两个 Web 上传入口随即暂停接收新 PDF。原定时和在途任务继续由原 worker 完成。同步停止旧上游投递或外部批处理计划。
3. 记录实际运行的 Git 版本和依赖；备份旧主库、编辑库和共享数据。SQLite 使用 backup API 或 sqlite3 的 .backup 建立包含 WAL 已提交内容的一致快照，其他数据库使用对应引擎备份。完整保留 shared/runtime、inputs、outputs、历史外链引用的 OSS/PDF 与本地未入 Git 的 LinkedIn 刊稿和回执。验收恢复后再停旧 worker。新服务数据库和 assets 目录也应独立备份。
4. 旧内容 ID 与 Drupal UUID、微信 media_id、LinkedIn URL 仍归原记录管理。首版的新投递使用新内容身份；历史稿要转交新系统更新时，须先核对并迁移对象映射。回退先停新写入，核对已产生的远端回执，再切换唯一写入方。

[完整重构设计](docs/superpowers/specs/2026-11-23-multichannel-publisher-design.md)
