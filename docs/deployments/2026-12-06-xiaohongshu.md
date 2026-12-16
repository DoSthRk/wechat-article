# 小红书图文交稿接入

2026-12-06，在用户登录的[创作服务平台](https://creator.xiaohongshu.com/)核实小红书号为 `8624752241`，页面昵称为「小红薯64EDE266」。该账号可以打开「发布图文笔记」编辑器。服务端仅保存目标小红书号，登录会话由运营的浏览器持有。

生产渠道 `xiaohongshu/genemedi` 的模式为 `assisted`。首次提交冻结小红书号、笔记文案与素材，交稿的封面在首位，内页按正文顺序排列。发布器收到核对人登记的相同小红书号与原生笔记 URL 后，将任务从 `awaiting_action` 改为 `published`。当日查看的开放平台申请表只开放 `basic_info`，`write_notes` 标为「规划中」，申请项不可选。[官方权限说明](https://openaccount.xiaohongshu.com/docs/scope)

生产发布包为 0.1.0 build 8，基于 build 7 增量更新。wheel SHA-256 为 `bbe88439d293f0e32cdd91bcb98008a77c3eb8c1a93510d3d1ddd338c68a8beb`。两个版本均归档在 `/opt/gm-publisher/releases/0.1.0/`。公网 API 和 worker 载入同一账号标识，渠道清单返回 11 个账号目标。跨项目导出使用 build 8 客户端。

《读研究，先问分母是谁》的内部交稿任务为 `pub_442f50ca0fe94b3fa7a23dff72e17ada`，目标 `xhs`。公网预览、交稿包导出以及两张 1080 × 1440 图片的顺序和字节比对通过。验收停在待人工发表，未向小红书上传素材、创建草稿或公开发文。[交稿回执](../../outputs/social/xiaohongshu-magnetismm3/线上交稿回执.json)
