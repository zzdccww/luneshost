# -*- coding: utf-8 -*-
import os
import time
import sys
import requests
from dotenv import load_dotenv
from seleniumbase import SB

load_dotenv()

LOGIN_URL = 'https://betadash.lunes.host'
SERVER_ID = '94046'
SERVER_URL = f'/servers/{SERVER_ID}'

# Turnstile 盲点击不稳定，整轮登录最多重试的次数
LOGIN_MAX_ATTEMPTS = 3
# 单轮内原地点击策略：先原生 GUI 点选，若超时未出 token 再用 CDP solve_captcha 补点
TURNSTILE_CLICK_STRATEGIES = ("gui", "cdp")


def get_env_or_throw(name):
    value = os.getenv(name)
    if not value:
        raise ValueError(f"环境变量 {name} 未设置")
    return value


def notify_telegram(ok, stage, msg, screenshot_path=None):
    token = os.getenv("TG_TOKEN")
    chat_id = os.getenv("TG_CHAT_ID")
    if not token or not chat_id:
        print("[WARN] TG_TOKEN 或 TG_CHAT_ID 未设置，跳过通知")
        return

    status_icon = "OK" if ok else "FAIL"
    text = (f"Lunes Auto: {status_icon}\nStage: {stage}\nInfo: {msg}\n"
            f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
        if screenshot_path and os.path.exists(screenshot_path):
            with open(screenshot_path, 'rb') as f:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id}, files={"photo": f}, timeout=20,
                )
    except Exception as e:
        print(f"[WARN] Telegram 通知发送失败: {e}")


def save_screenshot_safe(sb, filename):
    """兼容 CDP 模式与标准模式的截图辅助。"""
    try:
        if getattr(sb, "cdp", None) and not sb.is_connected():
            sb.cdp.save_screenshot(filename)
        else:
            sb.save_screenshot(filename)
    except Exception:
        try:
            sb.cdp.save_screenshot(filename)
        except Exception:
            pass


def get_turnstile_token_cdp(sb):
    """读取 Turnstile 隐藏字段的 token，未就绪返回空串。"""
    try:
        token = sb.cdp.evaluate(
            'document.querySelector(\'input[name="cf-turnstile-response"]\')?.value || ""'
        )
        return token if token and len(token) > 10 else ""
    except Exception:
        return ""


def log_browser_fingerprint_cdp(sb):
    """打印关键浏览器指纹，便于排查 CI 环境下的 Turnstile 校验差异。"""
    try:
        fp = sb.cdp.evaluate("""(() => {
            const c = document.createElement('canvas');
            const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
            const dbg = gl && gl.getExtension('WEBGL_debug_renderer_info');
            return {
                ua: navigator.userAgent,
                webdriver: navigator.webdriver,
                tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                webgl: !!gl,
                vendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
                renderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
            };
        })()""")
        print(f"[Debug] Browser FP: {fp}")
    except Exception as e:
        print(f"[Warn] 读取浏览器指纹失败: {e}")


def click_captcha_cdp(sb, label="", mode="gui"):
    """在 CDP 模式下等待验证码容器就绪后点选 Turnstile。"""
    print(f"[Step] 处理 Cloudflare Turnstile... {label}".rstrip())
    try:
        widget_sel = ('.g-recaptcha' if sb.cdp.is_element_present('.g-recaptcha')
                      else '.cf-turnstile')
        sb.cdp.wait_for_element_visible(f'{widget_sel} > div', timeout=15)
        sb.cdp.evaluate(
            f"document.querySelector({widget_sel!r})"
            "?.scrollIntoView({block: 'center', inline: 'nearest'});"
        )
        time.sleep(1)
        widget_rect = sb.cdp.get_gui_element_rect(widget_sel)
        print(f"[Debug] Turnstile widget ({mode}): {widget_sel} {widget_rect}")
        if mode == "cdp":
            sb.cdp.solve_captcha()
        else:
            sb.cdp.gui_click_captcha()
    except Exception as e:
        print(f"[Warn] Turnstile 点击异常: {e}")


def wait_turnstile_token_cdp(sb, timeout=24):
    """轮询等待 Turnstile token 就绪；返回 token（超时为空串）。"""
    print("[Step] 等待 Turnstile token 就绪...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        token = get_turnstile_token_cdp(sb)
        if token:
            print(f"[Step] Turnstile token 已就绪 (len={len(token)})")
            return token
        time.sleep(2)

    print("[Warn] Turnstile token 等待超时")
    return ""


def setup_display():
    if sys.platform.startswith("linux"):
        try:
            from pyvirtualdisplay import Display
            display = Display(visible=False, size=(1920, 1080))
            display.start()
            print("[Init] Virtual Display Started (Xvfb)")
            return display
        except ImportError:
            print("[Warn] pyvirtualdisplay not found, 跳过虚拟显示")
    return None


def main():
    username = get_env_or_throw('LUNES_USER')
    password = get_env_or_throw('LUNES_PASS')
    proxy = os.getenv('CHROME_PROXY') or None

    display = setup_display()

    # headless=False = 有头浏览器（依赖 Xvfb 虚拟显示）
    # Linux 无 GPU 环境下开启 SwiftShader WebGL，避免新版 Chrome 禁用软件 WebGL 导致 Turnstile 卡在 Verifying
    sb_kwargs = dict(uc=True, test=True, locale="en", proxy=proxy, headless=False)
    if sys.platform.startswith("linux"):
        sb_kwargs["chromium_arg"] = "--enable-unsafe-swiftshader"

    with SB(**sb_kwargs) as sb:
        try:
            # ==================== Phase 1: betadash 登录 ====================
            # 使用 CDP 模式断开 WebDriver 连接后再加载登录页，配合原生 GUI 点选通过 Turnstile
            print(f"[Step] 访问 {LOGIN_URL} (CDP Mode)")
            sb.activate_cdp_mode(LOGIN_URL)
            log_browser_fingerprint_cdp(sb)

            def fill_login_form_cdp():
                sb.cdp.wait_for_element_visible('input[name="email"]', timeout=20)
                sb.cdp.type('input[name="email"]', username)
                sb.cdp.type('input[name="password"]', password)

            print("[Step] 执行 betadash 登录...")

            # 整轮「填表 → 原地最多点击 TURNSTILE_CLICK_RETRIES 次 → 等 token → 提交 → 等跳转」
            for attempt in range(1, LOGIN_MAX_ATTEMPTS + 1):
                print(f"[Step] betadash 登录尝试 {attempt}/{LOGIN_MAX_ATTEMPTS}")
                if attempt > 1:
                    sb.cdp.open(LOGIN_URL)
                time.sleep(4)
                fill_login_form_cdp()
                time.sleep(6)

                token = get_turnstile_token_cdp(sb)
                if token:
                    print(f"[Step] Turnstile token 已就绪 (len={len(token)})")
                else:
                    for click_idx, click_mode in enumerate(TURNSTILE_CLICK_STRATEGIES, 1):
                        click_captcha_cdp(
                            sb,
                            f"betadash 第 {attempt} 轮，第 {click_idx}/{len(TURNSTILE_CLICK_STRATEGIES)} 次 ({click_mode})",
                            mode=click_mode,
                        )
                        token = wait_turnstile_token_cdp(sb, timeout=24)
                        if token:
                            break

                if not token:
                    print("[Warn] token 未就绪，跳过本轮提交")
                    sb.cdp.save_screenshot(f"01_turnstile_attempt_{attempt}.png")
                    continue

                sb.cdp.save_screenshot("01_filled_login.png")
                sb.cdp.click('button[type="submit"]')

                print("[Step] 等待登录跳转...")
                jumped = False
                for _ in range(25):
                    time.sleep(1)
                    if "login" not in sb.cdp.get_current_url():
                        jumped = True
                        break
                if jumped:
                    print(f"[Step] 登录成功: {sb.cdp.get_current_url()}")
                    break

                # 仍在登录页：先判定不可重试的硬失败
                page_src = sb.cdp.get_page_source()
                if "Invalid" in page_src:
                    notify_telegram(False, "betadash 登录", "凭据无效",
                                    "01_filled_login.png")
                    raise Exception("登录失败: 凭据无效")
                if "Too many" in page_src:
                    raise Exception("登录失败: 429 请求过频")

                print("[Info] 仍在登录页，重置表单后重试")
            else:
                sb.cdp.save_screenshot("99_login_failed.png")
                notify_telegram(False, "betadash 登录",
                                f"{LOGIN_MAX_ATTEMPTS} 轮 Turnstile 均失败",
                                "99_login_failed.png")
                raise Exception(
                    f"登录失败: {LOGIN_MAX_ATTEMPTS} 轮均未通过 Turnstile，"
                    f"仍在 {sb.cdp.get_current_url()}")

            sb.cdp.save_screenshot("02_dashboard.png")
            notify_telegram(True, "betadash 登录成功",
                            sb.cdp.get_current_url(), "02_dashboard.png")
            sb.reconnect(2)

            # ==================== Phase 2: 进入服务器详情 ====================
            from urllib.parse import urlparse
            parsed = urlparse(LOGIN_URL)
            base_url = f"{parsed.scheme}://{parsed.netloc}"
            target_url = f"{base_url}{SERVER_URL}"
            print(f"[Step] 进入服务器: {target_url}")

            sb.uc_open_with_reconnect(target_url, reconnect_time=5)
            time.sleep(3)

            if "login" in sb.get_current_url() or "Just a moment" in sb.get_title():
                print("[Info] 遇到 CF 验证，处理中...")
                sb.uc_gui_click_captcha()
                time.sleep(5)

            if SERVER_ID not in sb.get_current_url():
                print("[Warn] 重试服务器导航...")
                sb.uc_open_with_reconnect(target_url, reconnect_time=5)
                time.sleep(5)

            sb.save_screenshot("03_server_page.png")
            notify_telegram(True, "服务器页", "已进入服务器详情页", "03_server_page.png")

            # ==================== Phase 3: Open Panel → ctrl.lunes.host ====================
            print("[Step] 查找 Open Panel 链接...")
            panel_sel = 'a:contains("Open Panel")'
            sb.wait_for_element_visible(panel_sel, timeout=15)
            panel_href = sb.get_attribute(panel_sel, "href")
            print(f"[Step] 跳转控制面板: {panel_href}")

            sb.uc_open_with_reconnect(panel_href, reconnect_time=5)
            time.sleep(5)

            if "Just a moment" in sb.get_title() or "Verify" in sb.get_title():
                print("[Info] 控制面板有 CF 验证，处理中...")
                sb.uc_gui_click_captcha()
                time.sleep(5)

            ctrl_url = sb.get_current_url()
            print(f"[Debug] 控制面板 URL: {ctrl_url}")

            # ==================== Phase 4: Pterodactyl 登录（reCAPTCHA） ====================
            if "/auth/login" in ctrl_url:
                print("[Step] 需要 Pterodactyl 登录")

                # 等待页面完全加载（reCAPTCHA API + React）
                sb.wait_for_element_visible('button[type="submit"]', timeout=20)
                time.sleep(3)

                # 检测用户名字段（Pterodactyl 可能使用 user 或 username）
                user_sel = 'input[name="user"]'
                if not sb.is_element_present(user_sel):
                    user_sel = 'input[name="username"]'
                    if not sb.is_element_present(user_sel):
                        raise Exception("未找到用户名输入框 (user/username)")

                # 触发 React onChange——填写用户名
                input_name = user_sel.split('name="')[1].split('"')[0]
                sb.execute_script(f"""
                    var el = document.querySelector('input[name="{input_name}"]');
                    if (el) {{
                        var setter = Object.getOwnPropertyDescriptor(
                            window.HTMLInputElement.prototype, 'value').set;
                        setter.call(el, arguments[0]);
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                    }}
                """, username)

                # 填写密码
                sb.execute_script("""
                    var el = document.querySelector('input[name="password"]');
                    if (el) {
                        var setter = Object.getOwnPropertyDescriptor(
                            window.HTMLInputElement.prototype, 'value').set;
                        setter.call(el, arguments[0]);
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                    }
                """, password)
                time.sleep(1)

                sb.save_screenshot("99_ctrl_before_submit.png")

                # 提交（reCAPTCHA v2 invisible 由页面原生 grecaptcha 经干净代理 IP 自动求解）
                print("[Step] 提交 Pterodactyl 登录（原生 reCAPTCHA）...")
                sb.click('button[type="submit"]')

                # 等待登录跳转
                for i in range(25):
                    time.sleep(1)
                    curr = sb.get_current_url()
                    if "/auth/login" not in curr:
                        print(f"[Step] Pterodactyl 登录成功: {curr}")
                        break
                    if i == 5:
                        page = sb.get_page_source()
                        if "credentials" in page.lower() or "invalid" in page.lower():
                            sb.save_screenshot("99_ctrl_login_failed.png")
                            raise Exception("Pterodactyl 登录失败：凭据错误")
                else:
                    sb.save_screenshot("99_ctrl_login_failed.png")
                    raise Exception("Pterodactyl 登录失败，仍在 /auth/login")

            # ==================== Phase 5: 控制台 ====================
            print(f"[Step] 导航到服务器控制台: {panel_href}")
            sb.driver.set_page_load_timeout(15)
            try:
                sb.execute_script(f"window.location.href = '{panel_href}'")
            except Exception:
                pass
            time.sleep(10)

            sb.save_screenshot("04_console_page.png")
            notify_telegram(True, "控制台", sb.get_title(), "04_console_page.png")

            # ==================== Phase 6: Restart ====================
            print("[Step] 点击 Restart...")
            restart_sel = 'button:contains("Restart")'
            if sb.is_element_visible(restart_sel):
                sb.click(restart_sel)
                print("[Step] 已点击 Restart")
                notify_telegram(True, "重启", "已点击 Restart 按钮", "04_console_page.png")
            else:
                print("[Warn] 未找到 Restart 按钮")
                notify_telegram(False, "重启", "未找到 Restart 按钮", "04_console_page.png")

        except Exception as e:
            print(f"[Error] 流程异常: {e}")
            save_screenshot_safe(sb, "99_error.png")
            notify_telegram(False, "系统异常", str(e), "99_error.png")
            sys.exit(1)

    if display:
        display.stop()


if __name__ == "__main__":
    main()
