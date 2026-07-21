# 1688 货源采集台

本机工具：用浏览器 Cookie 直连 1688 商品页，解析成结构化 JSON，写入本地 RPA 队列。  
**不依赖第三方店铺 ERP 授权。** 仅监听 `127.0.0.1`，Cookie / 队列落在本地 `exports/`（勿提交）。

> 内部半自动运营工具，不是无人值守 SaaS。

## 快速开始

### 依赖

- Windows + 本机 Google Chrome
- Python 3.10+
- 可选：`playwright`（CDP / urllib 都失败时的回退）

```bash
pip install -r requirements.txt   # 可选依赖
```

### 启动 Web UI

```bash
python offer1688_web_server.py
```

浏览器打开：<http://127.0.0.1:8765>

### 推荐操作

1. 「新账号 / 重新登录」→ 调试 Chrome 登录 →「我已完成登录」
2. 之后下拉选择已保存账号
3. 粘贴 `detail.1688.com/offer/….html`
4. 无滑块：「预览产品信息」；有滑块：「浏览器采集」→ 过滑块 →「我已完成验证码」
5. 「加入 RPA 队列」

## 架构

```text
offer1688_web/                 前端
offer1688_web_server.py        本机 HTTP (127.0.0.1:8765)
cookie_store.py                多账号 Cookie
alibaba_1688_login.py          Chrome CDP 登录 / 注入 / 读页
fetch_1688_offer.py            CDP → urllib → Playwright + 解析
offer1688_product_info.py      产品信息出口
offer1688_rpa_export.py        RPA 交接 JSON
offer1688_rpa_pipeline.py      CLI 入队
```

采集优先级：CDP 读页 → urllib + Cookie → Playwright storage state。  
解析 PC 详情 `window.context`：标题、主图、SKU、价格、详情。

## CLI

```bash
python alibaba_1688_login.py
python fetch_1688_offer.py "https://detail.1688.com/offer/xxxx.html"
python offer1688_rpa_pipeline.py "https://detail.1688.com/offer/xxxx.html" --platform tiktok
```

环境变量（可选）：`ALIBABA_1688_COOKIE`

## 本地数据（gitignore）

```text
exports/
├── cookies/          # Cookie / storage / 调试 Chrome profile
└── rpa_queue/
    └── pending.json  # RPA 待处理队列
```

**禁止**提交 Cookie、账号、队列、日志。

## 边界

- 适合本机少量链接 + 人工过滑块
- 不适合公网多租户 / 无人值守海量采集
- 1688 页面改版可能需更新解析器
- 本仓库只产出队列；上架 TikTok/Shopee/TEMU 需下游 RPA
