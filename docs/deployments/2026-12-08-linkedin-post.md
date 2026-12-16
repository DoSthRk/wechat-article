# LinkedIn 公司主页外链短帖 API 接入

2026-12-08，生产发布器新增 `linkedin_post/genemedi`（`mode: api`，支持 `publish` 动作），保留原有 `linkedin/genemedi`（Newsletter 原生长文 `mode: assisted`）不变。

公司 LinkedIn Developer App（Client ID `86njmebysxmdg3`）已开通 **Community Management API（Development Tier）**，通过 OAuth2 授权码流程获取 `w_organization_social`、`r_organization_social`、`rw_organization_admin` 权限及可轮换的 `refresh_token`。通过 `organizationAcls` 核实管理员绑定的公司主页为 **Genemedi Biotech**（`vanityName: genemedi`，URN `urn:li:organization:19031110`）。凭据以 `0600` 权限保存在 `/var/lib/gm-publisher/linkedin-oauth/credentials.json`，刷新时通过文件锁和原子替换落盘。

直连测试显示应用主机出口访问 `api.linkedin.com` 返回 HTTP 451，因此新增独立 systemd 单元 `gm-publisher-linkedin-egress`，在 `127.0.0.1:17895` 提供带认证的本地出口代理，仅放行 `api.linkedin.com` 和 `www.linkedin.com`。

生产发布包为 `0.1.0 build 9`，基于 `build 8` 增量升级，wheel SHA-256 为 `41a0d0541e3877f0c6f459ae25e6c6c8f6db8f87d6ba84aafbe9395f97735897`，归档在 `/opt/gm-publisher/releases/0.1.0/`。跨项目客户端包同步更新为 `dist/genemedi-publisher-agent-kit-0.1.0-9.zip`。

验收结果：
- 生产服务 `gm-publisher-linkedin-egress`、`gm-publisher-api`、`gm-publisher-worker` 均为 `active`，本机 `/healthz` 返回 `{"ok":true}`。
- 以 `gmapp` 身份经 `gm-publisher-linkedin-egress` 只读核验 `GET /rest/organizations/19031110` 和 `GET /rest/posts`（`LinkedIn-Version: 202611`），均返回 HTTP 200，读回公司名 `Genemedi Biotech` 与历史帖子样本 `urn:li:ugcPost:7533825812123537408`。
- 公网 `publisher channels --json` 返回 `linkedin_post/genemedi`（`mode: api`, `configured: true`），`publisher preview` 通过。本次验收未向 LinkedIn 写入任何帖子；首篇授权外链短帖的写入回执留待实帖核验。
