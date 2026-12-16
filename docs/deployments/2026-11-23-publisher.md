# 发布器 0.1.0 生产部署记录

2026-11-23，验收范围为部署、只读渠道检查和预览。公网健康地址见[健康检查](https://publisher.lab.genemedi.cn/healthz)。API 位于同域 /v1，机读规范位于 /v1/openapi.json，业务接口使用 Bearer token。

公网 Nginx 使用该域名的独立证书。Certbot 续期 timer 已启用，续期成功后专用 hook 校验并重载 Nginx。API、worker 与旧文章工作台部署在同一台内网主机。新服务共享原有微信账号缓存和固定出口，使用独立的 /var/lib/gm-publisher 保存任务与回执。gm-publisher-api、gm-publisher-worker、gm-publisher-ingress 三个 systemd 单元均已启动并设为开机启动。

服务器保留已安装的 wheel 和依赖快照，位于 /opt/gm-publisher/releases/0.1.0/。wheel SHA-256 为 d3aa17bab02394e929ec5c4469f8b78a0f184f643fec40f719fd826a56d66eac。

## 验收结果

| 检查 | 观测结果 |
| --- | --- |
| 公司网络经公网域名访问 | HTTPS 健康检查 200，携带 token 能读取渠道和规范；无 token 访问渠道为 401，旧上传路径为 404 |
| 混合目标预览 | 同一请求返回英文 Blog、AAV 公众号、免疫客公众号、LinkedIn Newsletter 四份预览。原文依赖、目标栏目和上传后读回的图片字节均匹配 |
| Blog | Drupal JSON:API、OPTIONS 和文章读取均返回 200 |
| 微信 | 两个账号均可读取已发表文章列表 |
| 图片与飞书 | 可读取 OSS 对象，CDN 的图片样本返回 200 和 image/jpeg。飞书应用可获取 tenant token |
| 发布副作用 | 验收前后新库均为 0 个发布请求、0 个渠道投递、0 条通知。保存 1 个去重后的预览图片 |
| 本机 CLI | 连接修复后，这台 Mac 经公网域名完成 TLS 证书校验，健康检查返回 200，未携带 token 查询渠道返回 401。已安装的 CLI 通过认证，四个目标的预览、原文依赖、Newsletter 栏目及图片字节回读均已核验。本次复测仅调用渠道查询、素材和预览接口。 |

## 2026-11-26 TarMart 公众号增量接入

生产版本 0.1.0 build 1 在原发布包上新增 `wechat/tarmart` 账号。新 wheel 和原 wheel 均归档在 `/opt/gm-publisher/releases/0.1.0/`。新 wheel SHA-256 为 `6093dac6e0d912b94b94b00a2879deb559d44d71712671390ed7c724e19e0c0b`。API 和 worker 均已加载该账号的独立凭据。公网渠道列表返回五个目标，TarMart 的草稿和公开动作均通过预览，验收时 TarMart 实际投递数为零。

微信首次取 token 返回 `40164`。管理员将固定出口 `47.102.223.198` 加入 TarMart 公众号的 IP 白名单后，生产发布器成功取得新的微信 access_token，草稿箱返回 0 篇，已发表文章列表可读取。线上账号标识为 `wechat/tarmart`。本次验收仅调用只读接口，实际写入回执留待首篇授权稿件。

## 2026-12-01 CGT纵深公众号接入

线上账号标识为 `wechat/cgt`。0.1.0 build 3 基于生产 build 2 增加该账号，wheel SHA-256 为 `f15e099cf5200c4bfffa63fb5c69577506d73ca8620d3881840ad495c4e697b6`。账号凭据保存在生产发布器的受限环境文件中。

公网渠道清单已列出该账号，草稿和公开发表预览均通过。生产 worker 的微信出口成功取得访问令牌，草稿箱和已发表列表均返回 0 篇。验收结束时发布库中该账号的投递记录为 0 条。

## 2026-12-02 GeneMedi 公众号接入

线上账号标识为 `wechat/genemedi`。0.1.0 build 7 在生产 build 6 上增加此账号，wheel SHA-256 为 `aab1b428ef5eed39918adb94be41f4aef60024e16e7c49600b03cafb818a6cdd`。API 和 worker 均已加载账号配置，公网渠道清单列出五个公众号。GeneMedi 的草稿和公开发表预览均通过。

微信首次返回 `40164`。管理员将生产出口 `47.102.223.198` 加入白名单后，生产出口成功取得访问令牌。草稿箱计数为 1，已发表文章列表计数为 0。本次只做预览和读取，发布器内该账号的投递记录为 0。

## 旧系统与恢复

旧工作台保持运行。部署时盘点到 90 个旧任务，编辑工作台没有排队、定时、运行或结果待核的任务。旧自动 Blog 队列含 3 个失败任务，旧通知表有 6 条等待记录，均留在原系统。

备份存放于文章主机 /var/backups/gm-article-before-publisher-hw84c7tw/。备份包含原版本 d73692c25f57 的源码、Python 依赖清单、3 份 SQLite 一致性快照、inputs、outputs、runtime 和逐项盘点记录。已核验归档校验和，在独立目录恢复主库与编辑库并取得相同的盘点结果，同时比对了恢复的 inputs。新服务回退时先核对新库中的外部回执，再停专用 worker、API 和连接单元，撤下对应公网虚拟主机。
