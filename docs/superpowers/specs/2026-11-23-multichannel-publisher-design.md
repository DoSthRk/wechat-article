# 多渠道发布器重构方案

2026-11-23 · 设计提案，供实施评审。

## 产品边界

给任何能产出成稿的系统一个稳定入口。调用方交付标题、正文、语言、素材和投放目标，发布器完成渠道排版、素材上传、草稿写入或公开发布，并返回每个目标的真实回执。写作、翻译、内容审核和版权处理由上游完成。飞书作为可选的结果通知。

例如，同一篇中文稿可以只存入免疫客草稿箱，也可以先发中文 Blog，再把官网链接写入公众号的“阅读原文”。另一套系统可以只交一篇英文稿，直接发官网。每次提交只执行列出的目标。

## 仓库里哪些能力值得保留

| 能力 | 当前实现与约束 | 重构处置 |
| --- | --- | --- |
| GeneMedi Blog | Drupal 客户端已有 create、update、get 和草稿/公开状态。上层工作流还读取旧 Job、批准图包及原文 PDF，并校验 CMS 与公开页。 | 保留客户端、语言站点映射、资产上传和回读。新适配器直接接收指定语言的成稿；按需填写封面、产品系列、原文 PDF URL。 |
| 公众号 | 已有 AAV、免疫客两个账号的客户端、正文图上传、永久封面、草稿新增/更新。编辑工作台另有公开提交、轮询、已发正文回读。旧投放函数会先检查中文 Blog 和 PDF。 | 复用客户端、渲染与回读。草稿和公开发布是两个显式动作。仅在调用方要求用 Blog 作“阅读原文”时建立渠道依赖；沿用现有微信固定出口配置。 |
| LinkedIn | 项目约定以 Genemedi Biotech 公司主页发布英文 Blog 原文，默认进入 *GeneMedi articles & case study*。工作区已有一期的发布与修订记录；仓库内尚无可供服务调用的 Newsletter 原生长文发布客户端。 | 首版支持准备完整刊稿、编辑器交接、逐篇确认及登记核验回执。后续验证公司应用对原生刊稿的写入能力后，可替换执行方式。 |
| 飞书 | 已有按收件人发送、保存消息回执、处理重复通知的实现；旧触发条件绑定业务线和固定语言组合。 | 保留发送端。按本次请求的实际目标汇总，逐目标附草稿状态、公开链接或待处理原因；通知单独重试。 |

代码依据见 [Blog 客户端](../../../genemedi_blog/genemedi_blog.py)、[Blog 工作流](../../../utils/blog_pipeline.py)、[公众号客户端](../../../utils/wechat_client.py)、[旧草稿投放](../../../batch_processor.py)、[工作台公开发布](../../../editorial_worker.py)、[飞书通知](../../../utils/blog_notifications.py) 和[项目渠道约定](../../PROJECT.md)。

LinkedIn 官方公开文档描述了 Posts API 的外链文章卡片和公司主页编辑器中的 Newsletter 发刊流程。首版把公司主页、栏目、标题、完整英文正文、原文链接、配图和图注一并交接。运营在公司主页 Articles 和目标 Newsletter 核对同一期后登记原生 URL。修订已发稿时携带原文章 URL。若业务以后需要公司短帖推广，可单独增加渠道动作和验收标准。[Posts API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api) · [公司主页发刊说明](https://www.linkedin.com/help/linkedin/answer/a569569)

## 部署和代码组织

采用同仓的独立 Python 应用。公网 HTTPS 反向代理指向新 Flask/Gunicorn 入口；一个 systemd worker 执行渠道任务。首版按单机部署，SQLite WAL 放在持久卷，保存请求、内容快照、逐目标投放和平台回执。图片沿用现有 OSS/CDN；微信正文图和封面按目标账号上传。这个规模可以直接用数据库队列。单个渠道凭据缺失仅影响该账号的能力声明。

建议增加 `publisher/`，分别放 HTTP 入口、任务执行、存储和 `channels/{blog,wechat,linkedin}.py`。每个适配器声明可用动作、所需字段以及自动/辅助模式，实现渲染、执行和回读。先提取公共代码并让旧入口继续引用，再归档旧编排，避免通用模块反向导入 `batch_processor.py` 或编辑工作台。新应用的运行依赖只包含发布所需组件。

公网入口用 HTTPS 和一个可轮换的 Bearer token。渠道凭据仅由服务器读取；CLI 和 skill 只配置发布器地址和 token。账号用服务端别名选择，例如 `genemedi`、`immune`、`aav`。上游经授权提交明确的 `publish` 即可入队。旧任务继续走原有审核记录和权限。

## Agent 调用契约

HTTP API 是唯一的发布契约，提供 OpenAPI 描述。CLI 是 HTTP 客户端，负责读本地文件、上传素材、等待任务和输出 JSON。Skill 只说明如何从用户意图选账号与动作、组装请求、识别回执及接续待办。三种入口共享同一个任务 ID。

| 接口 | 用途 |
| --- | --- |
| `GET /v1/channels` | 返回账号、支持的动作、所需字段、执行方式和配置可用性。 |
| `POST /v1/assets` | 上传二进制，按内容哈希返回稳定的 `asset_id`。同一张图可跨稿件复用。 |
| `POST /v1/preview` | 使用与执行相同的渲染器返回各目标预览、缺失字段及依赖。预览阶段不写渠道。 |
| `POST /v1/publications` | 提交成稿和目标并持久入队，返回 HTTP 202、`publication_id` 和状态查询地址。 |
| `GET /v1/publications/{id}` | 查询逐目标结果、可执行的下一步、平台标识和公开链接。 |
| `POST /v1/publications/{id}/targets/{target}/retry` | 重试明确失败的单一目标，或以已有平台标识继续回读。 |
| `POST /v1/publications/{id}/targets/{target}/receipt` | 登记核对结果。LinkedIn 辅助发刊提交原生文章 URL、栏目及核验记录；远端写入结果不明时可绑定已查实的平台标识。 |

以下是建议请求。封面已由素材接口上传；CLI 可代办本地图片上传。这里写明先公开中文 Blog，再把回执 URL 用于免疫客草稿。

```json
{
  "content_id": "research-desk/microscopy-2026-11",
  "revision": "1",
  "variants": {
    "zh": {
      "format": "markdown",
      "title": "显微成像研究简报",
      "body": "本期整理了三种成像方式的适用场景。",
      "cover_asset_id": "asset_91ac"
    }
  },
  "targets": [
    {"id": "cn-blog", "channel": "blog", "account": "genemedi", "variant": "zh", "action": "publish"},
    {"id": "cn-wechat", "channel": "wechat", "account": "immune", "variant": "zh", "action": "draft",
     "source_url_from": "cn-blog"}
  ],
  "notify": ["feishu"]
}
```

- 正文支持 Markdown 或 HTML。调用方可直接上传图片，也可向素材接口提交公网 HTTPS 图片地址，服务端限时、限大小取回并返回内容哈希对应的资产 ID。CLI 可将正文中的网络图片和相对路径转换为资产引用。成稿引用固定版本，预览和执行共享该版本。Blog 转官网图片地址，微信转账号对应的正文图地址，封面按账号单独上传。
- 可为同一语言提供渠道专稿。每个 variant 可显式声明 `lang`，省略时使用其键名作为语言；例如 `wechat-copy` 和 `blog-copy` 均可声明 `lang: zh`。调用方交什么版本就用什么版本。
- 公众号可直接给 `source_url`、引用同批公开 Blog，或省略阅读原文。LinkedIn Newsletter 需要已公开的英文 Blog 作为依据，可给现有 URL，也可引用同批英文 Blog。预检验证引用存在、目标能产出公开 URL，且依赖无环。所有未受依赖影响的目标独立执行。
- 业务线可配置常用账号、署名或页尾模板。通用稿默认只做渠道排版；原项目的产品模块、PDF 引导图只随显式选用的模板添加。

建议 CLI 操作顺序如下。预览可按需使用，`submit` 以清单中的显式目标及动作为准。

```bash
publisher channels --json
publisher preview publication.json --json
publisher submit publication.json --idempotency-key microscopy-2026-11-r1 --json
publisher status pub_123 --json
publisher retry pub_123 --target cn-wechat --json
```

## 回执、更新和重试

| 执行结果 | Agent 可以据此报告什么 |
| --- | --- |
| Blog 草稿 / 公开 | 草稿回读 CMS UUID 后为 `drafted`。公开稿回读 CMS 字段、公开页面及所用图片后为 `published`，返回 UUID 和官网 URL。 |
| 公众号草稿 / 公开 | 草稿回读后为 `drafted`，返回 `media_id`。公开提交取得 `publish_id` 后为 `processing`；微信确认成功且正文回读通过后为 `published`，返回 `article_id` 和微信文章 URL。该动作对应 `freepublish`，群发消息另有语义。 |
| LinkedIn 原生刊稿 | 稿包就绪为 `awaiting_action`，返回公司主页、目标栏目、稿包及待办。逐篇确认、实际发刊并核对后才为 `published`，记录 LinkedIn 和官网两个 URL。 |
| 某目标失败或结果待核 | 返回目标、原因、`retryable` 和 `next_action`；同批已成功目标保留回执。依赖项失败时，下游显示 `blocked` 及原因。依赖恢复后只唤醒尚未执行的下游。 |

服务端有两层去重。请求携带 `Idempotency-Key`，相同 key 和相同载荷返回原任务，相同 key 改载荷返回 409。业务投放以 `content_id + revision + channel + account + lang + action` 唯一绑定内容和投放选项，换请求 key 也复用原目标；同一身份内容或选项冲突时要求新修订。跨修订保存目标对象映射，更新 Blog 复用 UUID，更新尚存的微信草稿复用 media_id，从草稿转公开也沿用已绑定对象。已公开微信文章的改稿须按账号已验证的能力单独处理，首次实现遇到这种请求返回清晰的能力限制。

worker 在远端写入前持久记录意图，获得平台 ID 后立即保存。进程中断后有 ID 就续查；写入可能成功但没有 ID 时进入 `uncertain`，先对账。同一内容在同一账号与语言上的写入串行。新修订入队前检查未决写入，新修订生效后禁止重试旧修订覆盖成品。平台已成功、仅回读超时时只重做核验。飞书按请求、结果阶段和收件人去重，草稿、部分成功和 LinkedIn 待人工处理均使用各自对应的通知文案。

## 迁移顺序与验收

| 阶段 | 实施内容 | 通过条件 |
| --- | --- | --- |
| 1 · 先交付 Blog | 增加独立入口、成稿契约、素材、任务回执及最薄 CLI。接入现有 Blog 客户端，建立每个语言站点与 UUID 的映射。 | 仅凭一篇外部英文稿能完成预览、建草稿、以同一 UUID 公开并读回。独立启动时无须配置模型、PDF 或微信账号。 |
| 2 · 接公众号 | 对接两账号的渲染、素材缓存、草稿和公开状态机。支持独立投放及可选的 Blog 原文依赖。 | 同一包可只投公众号草稿；另一个包能先发 Blog 再回填阅读原文。两个账号的 token、素材和回执隔离，公开提交后重启只续查。 |
| 3 · 接 LinkedIn、飞书和 skill | 交付 Newsletter 稿包与回执入口；通知按实际目标发送。发布 CLI 的 JSON 说明和 skill 示例。 | 同一请求能同时显示 Blog 已公开、公众号已存草稿、LinkedIn 待发刊。登记核验后只更新该刊稿，其他目标不会重发。 |
| 4 · 切换与归档 | 停止旧系统接收新 PDF；盘点旧草稿、定时、运行中、暂缓及结果待核任务。按内容划定唯一写入方；原队列可处理已授权在途任务，历史任务不批量重放。 | 新服务重启可恢复；核对迁移清单和历史链接后关闭旧 worker。旧版本和完整数据可恢复只读查询，回退前先停新写入并核对已产生的外部回执。 |

归档包括 PDF 提取/裁图、模型生成、翻译提示词、旧工作台及批处理入口。先固定可运行的 Git tag 和依赖，再独立备份旧任务库、编辑库（含 WAL 一致性备份）、inputs、outputs、素材及回执。Git 忽略的文件也要纳入清单。继续托管历史公开文章引用的图片与 PDF。需要接续编辑的历史稿，先建立旧 job、业务线、语言与外部 ID/URL 的映射再开写。现有定时任务按原计划处理；新 API 的预约能力可在基本发布链路验收后接入已有调度逻辑。

联调先走隔离账号或模拟平台，覆盖超时、重复提交、单渠道失败和进程重启。实际公开发文仍按原有业务授权执行。上述能力判断来自本工作区代码和已有记录；公网域名、生产账号当期写权限与新服务部署状态在实施时核实。
