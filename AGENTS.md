# AGENTS.md — wechat-article & gm-publisher

## Production Topology
- **Publisher API & Worker**: `genemedi-server3` `/opt/gm-publisher/` (`publisher.lab.genemedi.cn`, package `genemedi-publisher` built from `publisher/`).
- **Channels**: 10 full-API targets (Genemedi/TarMart blog, 5 WeChat accounts, LinkedIn Post, Facebook, Tumblr) + 4 assisted targets (LinkedIn Newsletter, Weibo, Xiaohongshu, Zhihu).
- **Remote**: `https://github.com/DoSthRk/wechat-article.git`.

## Workflow & Guardrails
- Run `pytest tests/test_publisher.py` before pushing publisher changes.
- Never commit `.env`, `tmp/`, `runtime/`, or OAuth token files.
