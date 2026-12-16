# 发布器项目交接

回答“哪些渠道已经配置”时，在项目终端查询生产发布器。这台 Mac 的客户端凭据已保存，同一条 shell 命令即可只读核对。

```sh
( . "$HOME/.config/genemedi-publisher/client.env" && "$HOME/.local/bin/publisher" channels --json )
```

按响应中的 `channel/account`、`configured`、`mode` 和 `actions` 回答。如果查询失败，说明错误并把线上状态标为待核。仓库中的适配器表示本地实现，`deploy/publisher/env.example` 列出部署参数。已发过的内容通过 `publisher status <publication_id>` 查询回执。

2026-12-08 核对到的渠道和回执如下，后续以实时查询为准。

- 公司 Newsletter 使用 `linkedin/genemedi`，线上已配置为人工发刊（`assisted`）。栏目为 GeneMedi articles & case study。任务 `pub_8c63839852014d9ba1ff08ac7f9c406a` 已登记原生文章链接，状态为 `published`。
- 公司主页外链短帖使用 `linkedin_post/genemedi`。当前工作区有 Posts API 适配器，生产清单尚未列出该目标。`LINKEDIN_CREDENTIALS_FILE` 属于这个适配器。用户仅问 Newsletter 或已有渠道时，可直接使用现有发布器客户端查询。
- 小红书使用 `xiaohongshu/genemedi`，线上已配置为图文交稿（`assisted`），绑定小红书号 `8624752241`。任务 `pub_442f50ca0fe94b3fa7a23dff72e17ada` 已生成交稿，状态为 `awaiting_action`，等待运营在创作服务平台发表并登记回执。
- 生产清单还列出 Blog、五个微信公众号、Facebook、Tumblr 和 Pinterest（Trial）。微博、知乎已有本地适配器，本次生产清单尚未列出。

客户端接入和各渠道操作见 [发布器接入说明](docs/publisher-agent-quickstart.md)。小红书交稿验收见 [部署记录](docs/deployments/2026-12-06-xiaohongshu.md)。
