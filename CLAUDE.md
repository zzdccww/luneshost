# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

自动化脚本：定时登录 [Lunes Host](https://betadash.lunes.host)（免费游戏服务器托管），进入指定服务器控制台并触发 Restart + 发送指令，用于保活免费服务器。核心难点是穿透两层人机验证。整个项目就是单文件 `main.py` + 一个 GitHub Actions 工作流。

## 命令

无构建、无 lint、无测试框架。

```bash
pip install -r requirements.txt   # seleniumbase / pyvirtualdisplay / requests / python-dotenv
python main.py                    # 运行完整自动化流程
```

- **本地运行**：需在项目根建 `.env`（见下方环境变量）。脚本用 `headless=False`（有头浏览器），Windows 直接弹出真实窗口；Linux 依赖 Xvfb 虚拟显示（`setup_display()` 仅在 `sys.platform == linux` 时启动 `pyvirtualdisplay.Display`）。
- **正式运行**：由 `.github/workflows/main.yml` 在 GitHub Actions（`ubuntu-latest`）执行，每周一 10:30 UTC 定时 + 手动 `workflow_dispatch`。CI 会 `apt-get install xvfb`。
- **调试产物**：流程各阶段截图（`01_*.png` ~ `05_*.png`、`99_*.png`）保存到根目录，CI 作为 `screenshots` artifact 上传（保留 3 天）。异常时截 `99_error.png`。

## 架构：main.py 的 7 阶段流水线

`main()` 内所有阶段在同一个 `with SB(uc=True, test=True, headless=False) as sb:` 上下文中顺序执行，任一阶段抛异常即被最外层 `except` 捕获，截图并发 Telegram 通知后 `sys.exit(1)`。理解本项目 = 理解这条链路和它跨越的**两个独立站点 + 两种验证码机制**：

1. **Phase 1 — betadash 登录**：`betadash.lunes.host`，Laravel 风格表单（`input[name=email/password]`）。验证码是 **Cloudflare Turnstile**，由 SeleniumBase UC 模式内置的 `sb.uc_gui_click_captcha()` 处理，脚本轮询 `input[name=cf-turnstile-response]` 的 value 判断 token 就绪。
2. **Phase 2 — 服务器详情页**：导航到 `/servers/{SERVER_ID}`，可能再遇 CF 挑战。
3. **Phase 3 — 跳转控制面板**：抓取页面上 `Open Panel` 链接的 href，跳到 `ctrl.lunes.host`（Pterodactyl 面板）。
4. **Phase 4 — Pterodactyl 登录（关键难点）**：`ctrl.lunes.host` 是 React 应用，验证码是 **reCAPTCHA v2 invisible**。这里不能用浏览器点选，而是：
   - 调外部打码服务 `solve_recaptcha()`（ohmycaptcha，YesCaptcha 兼容 API：`createTask` → 轮询 `getTaskResult`，最长 120s）拿到 `gRecaptchaResponse` token；
   - 用**原生 setter + dispatch input/change 事件**的 JS 注入方式填用户名/密码（绕过 React 受控组件，直接 `sb.type` 不会触发 onChange）；
   - **Mock `grecaptcha.execute`/`getResponse`** 让其返回预求解的 token，并写入 `[name=g-recaptcha-response]`。
5. **Phase 5 — 控制台**：用 `window.location.href` 跳回 `panel_href`（服务器控制台）。
6. **Phase 6 — Restart**：点击 `button:contains("Restart")`。
7. **Phase 7 — 发指令**：向 `input[placeholder="Type a command..."]` 输入 `working properly` 并回车。

**横切设施**：`notify_telegram()` 在每个关键阶段成功/失败时推送状态 + 截图（`TG_TOKEN`/`TG_CHAT_ID` 缺失则静默跳过）；`get_env_or_throw()` 强校验必需凭据。

## 环境变量

| 变量 | 来源 | 说明 |
|------|------|------|
| `LUNES_USER` / `LUNES_PASS` | 必需 | betadash + Pterodactyl 共用凭据 |
| `CAPTCHA_API_URL` / `CAPTCHA_API_KEY` | 必需（Phase 4） | 打码服务地址与 key，缺失则登录 ctrl 面板时抛异常 |
| `TG_TOKEN` / `TG_CHAT_ID` | 可选 | Telegram 通知，缺失则跳过 |
| `CHROME_PROXY` | 可选 | 传给 SeleniumBase 的浏览器代理 |
| `VLESS_URL` | 仅 CI | GitHub Secret，工作流据此动态生成 Xray 配置 |

## GitHub Actions 中的 Xray 代理链路

`main.yml` 的 `Setup Xray VLESS Proxy` 步骤是本项目 CI 的特殊之处：从 `VLESS_URL` secret **动态解析**生成 Xray 配置（内联 Python 脚本，支持 `tls`/`reality` 安全层与 `tcp`/`ws`/`grpc` 传输），后台启动 Xray 暴露本地 `http://127.0.0.1:8118`（HTTP）与 `:1080`（SOCKS）。随后所有出网流量（`CHROME_PROXY`/`HTTP_PROXY`/`HTTPS_PROXY`）都走该代理——目的是让 GitHub runner 用受控出口 IP 访问 Lunes，规避风控/地域限制。日志对 UUID/host 做脱敏。

## 需要修改时注意

- **写死的常量**在 `main.py` 顶部：`SERVER_ID='50692'`、`LOGIN_URL`、`RECAPTCHA_SITE_KEY`（Pterodactyl 面板固定 site key）。换服务器/账号需改这里。
- **选择器强依赖第三方站点 DOM**：betadash（Laravel）和 ctrl 面板（Pterodactyl React）任一改版都会导致选择器（`a:contains("Open Panel")`、`button:contains("Restart")`、`input[placeholder=...]` 等）失效。改选择器前应先跑一次看截图确认当前页面结构。
- **两种验证码不可混用处理方式**：Turnstile 走 UC 内置点选，reCAPTCHA 走外部打码 API + grecaptcha mock，别把逻辑套错站点。
- **流程无失败重试编排**（除少数阶段内的内联重试），任一步失败即整体退出；调整时保持每阶段的截图 + Telegram 通知不缺失，否则 CI 里无从排查。
