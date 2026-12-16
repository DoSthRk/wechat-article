# 其他项目的 agent 如何接入 GeneMedi 发布器

成稿可以放在调用方自己的项目里。下面的示例会预览中文 Blog、英文 Blog、免疫客公众号和 LinkedIn Newsletter。验收时只运行 `preview`，它会把示例封面上传到发布器的素材库，不会创建平台草稿、公开文章或发送飞书通知。

## 1. 准备 CLI 和 skill

**在已配置的这台 Mac 上**，同一用户的各个项目共用已安装的 `genemedi-publisher` skill 和 `publisher` 命令。打开项目后，在运行命令的 shell 中执行以下两行，再直接进入第 3 节。

~~~bash
export PATH="$HOME/.local/bin:$PATH"
source "$HOME/.config/genemedi-publisher/client.env"
~~~

**在新机器或新的 agent 用户下**，解压[跨项目客户端（build 8）](../dist/genemedi-publisher-agent-kit-0.1.0-8.zip)。在含有 `wheels/` 和 `preview.json` 的目录运行以下命令。适用于 macOS/Linux 和 Python 3.11 及以上版本，所需 Python 包均随包提供。

~~~bash
client_env="$HOME/.local/share/genemedi-publisher/venv"
python3 -m venv "$client_env"
"$client_env/bin/python" -m pip install --no-index --find-links ./wheels genemedi-publisher==0.1.0
export PATH="$client_env/bin:$PATH"

skill_dir="${CODEX_HOME:-$HOME/.codex}/skills/genemedi-publisher"
mkdir -p "$skill_dir"
install -m 644 "$client_env/share/genemedi-publisher/skills/genemedi-publisher/SKILL.md" "$skill_dir/SKILL.md"
~~~

可在项目指令中写：“使用 `$genemedi-publisher` 读取本项目的成稿并生成多渠道预览，返回各目标结果。”其他 agent 框架也可以读取同一份 `SKILL.md`，调用相同的 CLI 或 HTTP API。

## 2. 配置 API

CLI 的 `PUBLISHER_URL` 填服务根地址，CLI 会自行添加 `/v1`。新机器通过项目的 secret 配置注入服务负责人提供的 `PUBLISHER_TOKEN`。真实 token 只放在受限环境配置里，转发这份说明和安装包即可。

~~~bash
export PUBLISHER_URL=https://publisher.lab.genemedi.cn
: "${PUBLISHER_TOKEN:?请先在当前 shell 中注入 PUBLISHER_TOKEN}"
export PUBLISHER_TOKEN
publisher channels --json
~~~

线上清单包括 `blog/genemedi`、`wechat/immune`、`wechat/aav`、`wechat/tarmart`、`wechat/cgt`、`wechat/genemedi` 和 `linkedin/genemedi`。GeneMedi 公众号的目标填写 `"channel": "wechat", "account": "genemedi"`，CGT纵深和 TarMart 的账号标识分别为 `cgt` 和 `tarmart`。HTTP 客户端使用 `Authorization: Bearer <PUBLISHER_TOKEN>`。`GET /healthz` 用于检查连通性；`GET /v1/channels` 和 `GET /v1/openapi.json` 携带 token。返回 401 时检查当前进程是否加载了凭据。

五个公众号均支持**多图文（最多 8 篇合并为 1 条草稿 / 公开发布 / 群发）**：在 `wechat` 目标中用 `"articles"` 数组替代 `"variant"`，数组第 0 篇为头条大图、第 1~7 篇为次条小图，每篇可独立配置 `cover_file` 与 `source_url`（或引用同批 Blog 的 `source_url_from`），例如：

~~~json
{
  "content_id": "bundle/2026-12-16",
  "revision": "1",
  "variants": {
    "a1": {"lang": "zh", "title": "头条标题", "body_file": "1.md", "cover_file": "c1.png"},
    "a2": {"lang": "zh", "title": "次条标题", "body_file": "2.md", "cover_file": "c2.png"}
  },
  "targets": [{
    "id": "wx-bundle", "channel": "wechat", "account": "genemedi", "action": "mass",
    "articles": [
      {"variant": "a1", "source_url": "https://www.genemedi.cn/blog/p1"},
      {"variant": "a2", "source_url": "https://www.genemedi.cn/blog/p2"}
    ]
  }]
}
~~~

Facebook 主页链接帖使用 `facebook/genemedi`。在 variant 中提供 `digest` 作为短帖完整文案，目标填写 `action: publish` 和 `source_url`（也可引用同一请求的 Blog 公开目标）。用 `publisher preview` 核对短帖与外链。授权发布后再提交并查询 `publish_id` 和原帖 `url`。

LinkedIn 公司 Newsletter 使用已接入的 `linkedin/genemedi`，编辑在公司主页确认发刊。公司主页外链短帖另有本地适配器 `linkedin_post/genemedi`（`mode: api`），上线情况按 `publisher channels --json` 中该目标的配置状态核对。服务列出并配置短帖目标后，在 variant 中提供 `title` 和 `digest`（短帖文案，上限 3000 字），目标填写 `action: publish` 和 `source_url` 或 `source_url_from`。用 `publisher preview` 核对短帖与外链。授权提交后 worker 通过 LinkedIn Posts API 发帖并回读校验，返回帖子 URN（`publish_id`）和原生链接 `url`。

Tumblr 目标填写 `"channel": "tumblr", "account": "genemedi"`，对应主博客 `melissazhang`。variant 提供 `title`、`body` 和 `digest`，交稿显示标题、摘要及目标的 `source_url` 或 `source_url_from`。先用 `preview` 核对。获准建草稿时选 `draft`，正式发表使用 `publish`。同一份草稿转正时沿用 content_id 和 revision，并更换请求 key。返回 `drafted` 或 `published` 前会回读校验，公开帖的回执含原帖网址。

Pinterest 目标为 `pinterest/genemedi`，对应 `@xiaoyanzhang490`。以 `/v1/channels` 的 `access_tier` 和 `actions` 为准。Trial 使用 `action: trial`，指定 Sandbox 自有画板、JPEG/PNG 封面、标题、摘要和原文地址，预览返回 `environment: sandbox`。Sandbox 和正式环境各用独立的令牌与画板 ID。回读验证成功后状态为 `trial_created`，仅创建者可见。发 Pin 须授权 `boards:read`、`boards:write`、`pins:read`、`pins:write`，另用 `user_accounts:read` 核验账号。[Pinterest v5 官方接口](https://developers.pinterest.com/docs/api/v5/pins-create/) · [Sandbox 说明](https://developers.pinterest.com/docs/developer-tools/sandbox/)

小红书线上目标是 `xiaohongshu/genemedi`，模式为 `assisted`。渠道清单的 `creator_account_id` 为已绑定的小红书号 `8624752241`。清单指定 `cover_file`、标题和正文，其余配图以 Markdown 图片按上传顺序放入正文。可选的 `source_url` 供编辑核对来源。用 build 8 或以上客户端执行 `publisher handoff`，从交稿包下载有序图片并打开[官方图文编辑器](https://creator.xiaohongshu.com/publish/publish?target=image)。账号持有人确认发表后，核对作者和原生笔记，回执填写 `url`、`account_id` 和 `verified_by`。示例见[已绑定账号的首份交稿](../outputs/social/xiaohongshu-magnetismm3/小红书公司账号交稿.html)。

支持微博和知乎的服务还会列出 `weibo/genemedi` 和 `zhihu/genemedi`。知乎为 `assisted` 模式；微博默认 `assisted`，服务端配置 `WEIBO_CREDENTIALS_FILE`（微博开放平台应用且已绑定中文官网安全域名）后自动切为 `mode: api`，直接调用 `statuses/share` 发布短帖（可选带 1 张封面图，文案不含 `#话题#`）并回读原帖链接。两者可以共用一份中文成稿，微博取 `digest`，知乎取全文与配图。例如为已有中文官网文章准备交稿或发帖时可使用以下清单，并将域名和路径替换为实际的公开原文。

~~~json
{
  "content_id": "research/brief-zh",
  "revision": "1",
  "variants": {"zh": {"title": "文章标题", "body_file": "article.md", "digest": "审定的微博短帖文案。"}},
  "targets": [
    {"id":"weibo","channel":"weibo","account":"genemedi","variant":"zh","action":"publish","source_url":"https://www.genemedi.cn/blog/brief-zh"},
    {"id":"zhihu","channel":"zhihu","account":"genemedi","variant":"zh","action":"publish","source_url":"https://www.genemedi.cn/blog/brief-zh"}
  ]
}
~~~

收到 `awaiting_action` 后，用对应版本的 CLI 分别执行 `publisher handoff PUB --target weibo --output weibo.html` 和 `publisher handoff PUB --target zhihu --output zhihu.html`。微博可打开交稿中的预填分享页，知乎可打开编辑器并核对导入后的配图和图注。运营使用公司账号核验公开稿后，通过 `publisher receipt` 登记原帖的 `url` 与 `verified_by`。

## 3. 从项目目录预览

接入包内的 `preview.json` 和 `cover.png` 可直接运行。若只收到这份说明，将下方 JSON 保存为 `preview.json`，并在同目录放一张名为 `cover.png` 的 PNG 图片。公众号需要封面。

~~~json
{
  "content_id": "example-project/november-brief",
  "revision": "1",
  "variants": {
    "zh": {
      "title": "十一月研究简报",
      "body": "本期介绍团队最新的研究进展。",
      "cover_file": "cover.png"
    },
    "en": {
      "title": "November research brief",
      "body": "This issue covers the team's latest research."
    }
  },
  "targets": [
    {"id": "blog-zh", "channel": "blog", "account": "genemedi", "variant": "zh", "action": "publish"},
    {"id": "blog-en", "channel": "blog", "account": "genemedi", "variant": "en", "action": "publish"},
    {"id": "wechat-zh", "channel": "wechat", "account": "immune", "variant": "zh", "action": "mass", "source_url_from": "blog-zh"},
    {"id": "linkedin-en", "channel": "linkedin", "account": "genemedi", "variant": "en", "action": "publish", "source_url_from": "blog-en"}
  ]
}
~~~

~~~bash
publisher preview preview.json --json
~~~

检查返回的 `targets`，应有四项，每项含 `body_html`。公众号应有 `cover`，`source_url_from` 为 `blog-zh`，表示正式执行时会用中文 Blog 链接作“阅读原文”。LinkedIn 的来源应为 `blog-en`，栏目为 `GeneMedi articles & case study`。LinkedIn 正式流程会准备英文刊稿，交由编辑者在公司 Newsletter 发刊并登记回执。

接自己的成稿时，换成项目专属的 `content_id`。可将 `body` 换成 `"body_file": "article.md"`；正文图片相对正文文件目录，`cover_file` 相对清单目录。需要预览 AAV 公众号时，将微信目标的 `account` 改为 `aav`。

## 直接使用 HTTP 的等价示例

以下命令使用 `curl` 和 `jq`，读取同一份 `preview.json`。HTTP 调用方先上传封面，再用返回的 `asset_id` 替换 CLI 专用的 `cover_file`。正文已内嵌在示例中。

~~~bash
set -o pipefail
asset_id=$(curl -fsS "$PUBLISHER_URL/v1/assets" \
  -H "Authorization: Bearer $PUBLISHER_TOKEN" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @cover.png | jq -er '.asset_id')

jq --arg id "$asset_id" '.variants.zh |= (del(.cover_file) + {cover_asset_id: $id})' preview.json |
  curl -fsS "$PUBLISHER_URL/v1/preview" \
    -H "Authorization: Bearer $PUBLISHER_TOKEN" \
    -H "Content-Type: application/json" \
    --data-binary @- |
  jq '.targets[] | {id, account, action, source_url_from, newsletter}'
~~~

收到明确的建草稿或公开发布授权后，再针对获准的清单调用 `publisher submit` 并提供 `--idempotency-key`。相同请求重试时沿用同一个 key，用 `publisher status` 查询逐目标回执。`drafted` 表示草稿已写入，`published` 表示已核验公开，`awaiting_action` 表示仍有平台操作待完成。
