# Pinterest API 接入

Genemedi 的 [GeneMedi Blog Publisher](https://developers.pinterest.com/apps/1647487/)（App ID 1647487）已获 Trial 权限。线上目标为 `pinterest/genemedi`，绑定 `@xiaoyanzhang490`。公司专用出口在回环地址提供带认证的服务，仅允许 `api.pinterest.com` 和 `api-sandbox.pinterest.com`。

生产 API 已核验 OAuth 身份和自有画板，包含正式 `drug discovery` 画板（ID 191754965323470059）。创建 Pin 需要 boards:read、boards:write、pins:read、pins:write，账号核对另用 user_accounts:read。正式端点拒绝 Trial 应用创建 Pin，返回 HTTP 403、code 29。初次投递 `pub_8f1554fa5f5045dbbd10b98e90e271dc` 未取得 Pin ID。

0.1.0 build 6 使用互相隔离的令牌、刷新路径和目标端点。Trial 请求只使用官方 Sandbox，Standard 请求使用正式 API。公网预览返回对应环境。build 6 的 wheel SHA-256 为 `69b3e65629a1ca7b15b039bb864f7ef2158f9fedbefddb4f4b53250e440d258f`，归档在 `/opt/gm-publisher/releases/0.1.0/`。

Sandbox 账号已验证。正式画板 ID 在 Sandbox 返回 404；分页列举未返回同名测试板，尝试新建同名板时 Pinterest 返回 HTTP 400、code 58（名称已占用）。正式画板未被修改。[Sandbox 官方说明](https://developers.pinterest.com/docs/developer-tools/sandbox/)

经确认后，创建了 Sandbox 测试板 `drug discovery — GeneMedi API Sandbox 1647487`（ID `191754965323561279`）。生产发布器将获准的 GT Radar MagnetisMM-3 随访稿作为一条 Trial Pin 发往该板。API 核对画板、图片、文案和官网外链，列表内只有一个匹配结果，创建者网页可见[原生 Pin 191754896631612923](https://www.pinterest.com/pin/191754896631612923/)。[试发回执](../../outputs/pinterest/standard-1647487/sandbox-trial-receipt.json)

Standard 升级演示视频共 39 秒，H.264、1600 × 900、24 fps，展示真实 OAuth、选板、预览、创建、回执及原生 Pin。视频上传成功并完成人机验证后，已在刷新后的 My apps 列表核实应用 1647487 的升级状态为 `Upgrade to Standard access pending`，当前权限为 `Trial access active`。[审核状态记录](../../outputs/pinterest/standard-1647487/upgrade-status.json)
