---
name: genemedi-publisher
description: 查询 GeneMedi 发布器线上渠道配置和历史回执，按渠道投放成稿，为公司 LinkedIn Newsletter、小红书等平台准备交稿。
---

使用已安装的 publisher 命令。调用方环境提供 PUBLISHER_URL 和 PUBLISHER_TOKEN。HTTP 契约位于服务端 /v1/openapi.json。判断线上配置时先运行 `publisher channels --json`，核对目标的 `configured`、`mode` 和 `actions`。已配置的 Mac 可从任意目录运行 `( . "$HOME/.config/genemedi-publisher/client.env" && "$HOME/.local/bin/publisher" channels --json )`。

按照用户指定的账号、语言和动作填写清单。content_id 表示稳定的内容身份，修改定稿用新 revision。每个 target 指明 id、channel、account、variant、action。不同语言及渠道可引用各自成稿。Markdown/HTML 放在 variants 的 body，也可用 CLI 的 body_file。封面使用 cover_file 或已上传的 cover_asset_id，公众号需要封面。例如只给官网存一篇草稿可用以下清单。

~~~json
{"content_id":"research/brief-1","revision":"1","variants":{"en":{"title":"Research brief","body_file":"article.md"}},"targets":[{"id":"site","channel":"blog","account":"genemedi","variant":"en","action":"draft"}]}
~~~

按需运行 publisher preview FILE --json。授权投放时运行 publisher submit FILE --idempotency-key KEY --json，重试网络请求沿用同一 KEY。公众号（`aav`、`immune`、`tarmart`、`cgt`、`genemedi`）默认使用 `"action": "mass"` 群发（走微信 `message/mass/sendall`，文章展示在公众号主页并推送给关注粉丝，认证订阅号每号每日 1 次，带 `clientmsgid` 防重）；当天配额已用完或仅需永久公开链接不进主页时用 `"action": "publish"`（`freepublish`）；仅当用户明确要求“只存草稿”时才选 `"action": "draft"`。公众号“阅读原文”可直接提供 source_url，或用 source_url_from 引用同批 Blog 公开目标。公众号还原生支持**多图文（最多 8 篇合并为 1 条草稿 / 群发 / 发布）**：在 target 中用 `"articles": [{"variant":"a1","source_url":"..."},{"variant":"a2","source_url":"..."}]` 替代 `"variant"`（第 0 篇为头条，1..7 篇为次条，各篇可配独立封面与阅读原文）。用户需要飞书结果通知时填写 notify 为 ["feishu"]。

用 publisher status PUB --wait 60 --json 查询每个目标。drafted 报草稿，processing 表示平台处理中，published 附实际链接。failed 可按返回原因处理后运行 publisher retry PUB --target TARGET。uncertain 先核对平台已有对象，由有依据的操作者运行 publisher receipt PUB --target TARGET --file receipt.json。blocked 跟进上游目标。

同一篇内容或同一天分多次提交多个渠道后，不要逐条开启 `notify`，改在全部完成后运行 `publisher digest PUB_ID_1 PUB_ID_2 ... [--title "标题"] --json`（或调 `POST /v1/notifications/digest`），将多个 publication 合并成一张飞书卡片按路由（个人/群聊）统一发出。

LinkedIn Newsletter 使用 `linkedin/genemedi`（`mode: assisted`）。`awaiting_action` 时运行 `publisher handoff PUB --target TARGET --output issue.html` 交付稿包，核对刊发后登记 `url`、`newsletter` 和 `verified_by`。只有当线上清单列出 `linkedin_post/genemedi` 且已配置时，才可用该目标发布公司主页外链短帖。短帖使用 Posts API，填写成稿的 `title`、`digest` 和目标的 `source_url` 或 `source_url_from`。

小红书图文交稿使用 `xiaohongshu/genemedi`（`mode: assisted`）。从渠道清单读取 `creator_account_id`，用 `publisher handoff` 导出文案、封面和有序配图。运营在绑定账号发表后登记原生笔记链接、账号和核对人。

渠道清单出现 `weibo/genemedi` 或 `zhihu/genemedi` 时，可选中文 variant、`publish` 动作及中文 Blog 的 `source_url` 或 `source_url_from`。微博另填 `variant.digest` 作为完整短帖文案（API 模式下不含 `#话题#`，可选附封面图）；若 `weibo/genemedi` 为 `mode: api`，提交后由服务端自动直发并回读原帖链接；若为 `mode: assisted`（及知乎），通过 `publisher handoff` 导出交稿并由运营确认发表后登记 `url` 和 `verified_by`。
