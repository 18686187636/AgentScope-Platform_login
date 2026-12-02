#!/usr/bin/env python3
import os
import sys
import json
import time
import re
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from datetime import datetime, timezone, timedelta

# ---------- 时区 ----------
BEIJING_TZ = timezone(timedelta(hours=8))

HEADLESS = os.getenv("HEADLESS", "true").lower() == "true"
TG_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT = os.getenv("TG_CHAT_ID", "")

LOGIN_URL = "https://platform.agentscope.io/login"
DEPLOY_URL = "https://platform.agentscope.io/deploy"

# ---------- 关键词 ----------
# 部署按钮：精确匹配（"Deploy QwenPaw" 对应 <a href="/deploy">Deploy QwenPaw</a>）
DEFAULT_DEPLOY_KEYWORDS = ["Deploy QwenPaw", "一键部署 QwenPaw", "部署"]
# QWENPaw 打开按钮
DEFAULT_QWEN_KEYWORDS = ["Open QWENPAW", "打开 QWENPAW", "打开QWENPAW"]
# 弹窗关闭关键词：已移除 "关闭"/"Close"/"明白"/"了解" 等宽泛词，
# 避免误命中插件卡片描述（上一次日志失败的根因）
DEFAULT_NOTIFICATION_KEYWORDS = [
    "Got it", "Got It", "OK", "Okay", "I Know",
    "知道了", "我知道了", "不再提示",
]


def _merge_env(env_name, defaults):
    env_val = os.getenv(env_name, "")
    if env_val:
        items = [t.strip() for t in env_val.split(",") if t.strip()]
        return list(dict.fromkeys(items + defaults))
    return defaults


DEPLOY_KEYWORDS = _merge_env("BUTTON_DEPLOY", DEFAULT_DEPLOY_KEYWORDS)
QWEN_KEYWORDS = _merge_env("BUTTON_QWENPAW", DEFAULT_QWEN_KEYWORDS)
NOTIFICATION_KEYWORDS = _merge_env("BUTTON_NOTIFICATION", DEFAULT_NOTIFICATION_KEYWORDS)


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


def send_tg(msg):
    if TG_TOKEN and TG_CHAT:
        try:
            requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": msg},
                timeout=10,
            )
        except Exception as e:
            log(f"Telegram 发送失败: {e}")


def screenshot(page, name):
    try:
        page.screenshot(path=f"{name}.png")
        log(f"📸 截图: {name}.png")
    except Exception as e:
        log(f"截图失败 {name}: {e}")


def safe_wait_load(page, timeout=8000):
    """用 domcontentloaded 替代 networkidle，避免 SPA 上随机超时。"""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout)
    except PlaywrightTimeoutError:
        pass


def wait_for_token(page, timeout=60000):
    try:
        page.wait_for_function(
            "() => localStorage.getItem('accessToken') !== null", timeout=timeout
        )
        return True
    except PlaywrightTimeoutError:
        try:
            err = page.get_by_text(re.compile(r"错误|Error|失败|invalid", re.I))
            if err.count():
                log(f"❌ 登录失败提示: {(err.first.inner_text() or '')[:100]}")
        except Exception:
            pass
        return False


def click_by_keywords(page, keywords, total_timeout=60000):
    """
    找到并点击第一个可见、可用、文本包含关键词的元素。
    覆盖 button / a[role=button] / [role=button] / a / input[submit|button]。
    —— 关键修复：补上了普通 <a> 标签，这样 <a href="/deploy">Deploy QwenPaw</a> 才能被找到。
    —— 文本长度限制 ≤ 60，避免命中大段插件描述。
    """
    start = time.time()
    selectors = [
        "button",
        "a[role='button']",
        "[role='button']",
        "a",  # ← 关键修复
        "input[type='submit']",
        "input[type='button']",
    ]
    while (time.time() - start) * 1000 < total_timeout:
        for sel in selectors:
            try:
                elements = page.query_selector_all(sel)
            except Exception:
                continue
            for el in elements:
                try:
                    if not el.is_visible() or not el.is_enabled():
                        continue
                    text = (el.text_content() or "").strip()
                    if not text:
                        text = (el.get_attribute("value") or "").strip()
                    if not text or len(text) > 60:
                        continue
                    text_lower = text.lower()
                    for kw in keywords:
                        if kw.lower() in text_lower:
                            log(f"✅ 命中关键词 '{kw}' → '{text[:60]}'")
                            try:
                                el.scroll_into_view_if_needed(timeout=1000)
                            except Exception:
                                pass
                            try:
                                el.click(timeout=3000)
                                log("✅ 点击成功")
                                return text
                            except Exception as e:
                                log(f"常规点击失败 ({e})，尝试 JS 点击")
                                try:
                                    page.evaluate("(e) => e.click()", el)
                                    log("✅ JS 点击成功")
                                    return text
                                except Exception as e2:
                                    log(f"JS 点击也失败: {e2}")
                                    continue
                except Exception:
                    continue
        time.sleep(1)
    log(f"❌ 在 {total_timeout}ms 内未找到包含关键词的按钮：{keywords}")
    return None


def dismiss_popups(page, keywords=None, max_clicks=8, interval=0.6):
    """
    安全关闭弹窗：
    - 只点 <button>，绝不点 <a> / 任意 <div>
    - 文本长度 ≤ 30，避免命中正文/插件描述
    - 优先在 [role=dialog] / .ant-modal 等弹窗容器内查找
    —— 上一次失败就是因为关键词"关闭"命中插件卡片描述，误导航到详情页。
    """
    if keywords is None:
        keywords = NOTIFICATION_KEYWORDS

    clicked = 0
    dialog_selectors = [
        "[role='dialog']", "[role='alertdialog']",
        ".ant-modal", "[class*='Modal']",
        "[class*='Dialog']", "[class*='dialog']",
        "[class*='popup']", "[class*='Popup']",
    ]
    for _ in range(max_clicks):
        hit = None
        # ① 优先弹窗容器内
        for csel in dialog_selectors:
            try:
                container = page.locator(csel)
                if not container.count():
                    continue
            except Exception:
                continue
            for kw in keywords:
                try:
                    btn = container.first.get_by_role("button", name=kw)
                    if btn.count() > 0 and btn.first.is_visible():
                        btn.first.click(timeout=2000)
                        hit = kw
                        break
                except Exception:
                    continue
            if hit:
                break
        # ② 兜底：全页 <button>
        if not hit:
            for kw in keywords:
                try:
                    btns = page.get_by_role("button", name=kw)
                    for i in range(min(btns.count(), 5)):
                        b = btns.nth(i)
                        try:
                            txt = (b.inner_text() or "").strip()
                            if b.is_visible() and 0 < len(txt) <= 30:
                                b.click(timeout=2000)
                                hit = kw
                                break
                        except Exception:
                            continue
                    if hit:
                        break
                except Exception:
                    continue
        if not hit:
            break
        clicked += 1
        log(f"🔔 关闭弹窗（第 {clicked} 次）: '{hit}'")
        page.wait_for_timeout(int(interval * 1000))

    if clicked:
        log(f"✅ 共关闭 {clicked} 个弹窗")
    else:
        log("ℹ️ 未发现弹窗")
    return clicked


def process_account(username, password, account_index):
    log(f"--- 开始处理账号 {account_index}: {username} ---")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1280, "height": 720})
        page = context.new_page()
        try:
            # ---------- 登录 ----------
            log(f"🌐 访问登录页面: {LOGIN_URL}")
            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            safe_wait_load(page, 8000)
            page.wait_for_timeout(2000)
            screenshot(page, f"01_login_{account_index}")

            token = page.evaluate("() => localStorage.getItem('accessToken')")
            if token:
                log("ℹ️ 已检测到 accessToken，跳过登录")
            else:
                log("📝 填写登录表单...")
                username_input = page.wait_for_selector("#account", timeout=10000)
                username_input.fill(username)
                log("✅ 已填写邮箱")

                password_input = page.wait_for_selector("#password", timeout=10000)
                password_input.fill(password)
                log("✅ 已填写密码")

                log("⏳ 按 Enter 键提交登录...")
                password_input.press("Enter")
                screenshot(page, f"04_after_enter_{account_index}")

                log("⏳ 等待 accessToken 出现...")
                success = wait_for_token(page, timeout=30000)
                if not success:
                    log("Enter 未触发登录，尝试点击登录按钮")
                    for label in ["登录", "Sign In", "Login"]:
                        try:
                            btn = page.get_by_role("button", name=label)
                            if btn.count() and btn.first.is_visible():
                                btn.first.click(timeout=3000)
                                success = wait_for_token(page, timeout=30000)
                                break
                        except Exception:
                            continue
                if not success:
                    screenshot(page, f"05_login_failed_{account_index}")
                    raise RuntimeError(f"账号 {account_index} 登录失败")

            log(f"✅ 账号 {account_index} 登录成功")
            screenshot(page, f"06_logged_in_{account_index}")
            page.wait_for_timeout(1500)

            # ---------- 0. 安全关闭弹窗（只点 <button>，短文本） ----------
            log(f"🔔 关闭可能的弹窗（关键词：{NOTIFICATION_KEYWORDS}）")
            dismiss_popups(page)
            screenshot(page, f"06b_after_dismiss_{account_index}")

            # ---------- 1. 若被误导航到插件/详情页，回首页 ----------
            if "/deploy" not in page.url and ("/plugin" in page.url or "/agent/" in page.url):
                log(f"⚠️ 当前不在预期页 {page.url}，返回首页")
                page.goto("https://platform.agentscope.io/", wait_until="domcontentloaded")
                safe_wait_load(page, 5000)
                page.wait_for_timeout(1500)
                dismiss_popups(page)

            # ---------- 2. 点击部署按钮（Deploy QwenPaw） ----------
            log(f"🔍 查找部署按钮（关键词：{DEPLOY_KEYWORDS}）")
            clicked = click_by_keywords(page, DEPLOY_KEYWORDS, total_timeout=30000)
            if clicked:
                log(f"✅ 已点击部署按钮 '{clicked[:40]}'")
                try:
                    page.wait_for_url(re.compile(r".*/deploy.*"), timeout=15000)
                    log("✅ 已跳转到 /deploy 页面")
                except PlaywrightTimeoutError:
                    log(f"⚠️ 未检测到 URL 跳转，当前 URL: {page.url}")
                page.wait_for_timeout(2000)
            else:
                log("ℹ️ 未找到部署按钮，直接导航到 /deploy")
                page.goto(DEPLOY_URL, wait_until="domcontentloaded", timeout=30000)
                safe_wait_load(page, 5000)
                page.wait_for_timeout(2000)

            screenshot(page, f"07_deploy_clicked_{account_index}")
            dismiss_popups(page)
            screenshot(page, f"07b_deploy_dismissed_{account_index}")

            # 部署页面上如果还有一次 Deploy 按钮，幂等再点一次
            if "Deploy" in page.content():
                retry = click_by_keywords(page, DEPLOY_KEYWORDS, total_timeout=8000)
                if retry:
                    log(f"✅ 部署页二次点击 '{retry[:40]}'")
                    page.wait_for_timeout(3000)
                    dismiss_popups(page)

            # ---------- 3. 等待部署就绪（轮询 QWENPaw 按钮出现） ----------
            log("⏳ 等待部署就绪（最多 60 秒）...")
            for wait_i in range(12):
                page.wait_for_timeout(5000)
                dismiss_popups(page)
                # 只做"是否出现"探测
                found = False
                for kw in QWEN_KEYWORDS:
                    try:
                        for sel in ["button", "a[role='button']", "[role='button']", "a"]:
                            for el in page.query_selector_all(sel):
                                try:
                                    if not el.is_visible() or not el.is_enabled():
                                        continue
                                    txt = (el.text_content() or "").strip()
                                    if 0 < len(txt) <= 60 and kw.lower() in txt.lower():
                                        found = True
                                        break
                                except Exception:
                                    continue
                            if found:
                                break
                        if found:
                            break
                    except Exception:
                        continue
                if found:
                    log(f"✅ QWENPaw 按钮已就绪（等待 {5 * (wait_i + 1)}s）")
                    break
                log(f"⏳ 等待中 ({wait_i + 1}/12)")

            # ---------- 4. 点击 Open QWENPAW（可能开新窗口） ----------
            log(f"🔍 查找 QWENPaw 按钮（关键词：{QWEN_KEYWORDS}）")
            qwen_clicked = None
            try:
                with context.expect_page(timeout=10000) as new_page_info:
                    qwen_clicked = click_by_keywords(page, QWEN_KEYWORDS, total_timeout=60000)
                    if not qwen_clicked:
                        raise RuntimeError(f"账号 {account_index} 无法点击 QWENPaw 按钮")
                new_page = new_page_info.value
                safe_wait_load(new_page, 10000)
                log("✅ 新页面（QwenPaw）已加载")
                screenshot(new_page, f"09_qwen_newpage_{account_index}")
                try:
                    new_page.close()
                except Exception:
                    pass
            except RuntimeError:
                raise
            except PlaywrightTimeoutError:
                log("ℹ️ 未检测到新页面，可能在当前页打开")
                safe_wait_load(page, 8000)
                screenshot(page, f"09_qwen_currentpage_{account_index}")

            log(f"🎉 账号 {account_index} 处理成功")
            try:
                browser.close()
            except Exception:
                pass
            return True

        except Exception as e:
            log(f"❌ 账号 {account_index} 异常: {e}")
            try:
                screenshot(page, f"error_{account_index}")
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
            return False


def run():
    accounts_json = os.getenv("ACCOUNTS_JSON", "")
    if accounts_json:
        try:
            accounts = json.loads(accounts_json)
        except Exception:
            log("❌ 解析 ACCOUNTS_JSON 失败")
            sys.exit(1)
    else:
        username = os.getenv("AGENTSCOPE_USERNAME", "")
        password = os.getenv("AGENTSCOPE_PASSWORD", "")
        if not username or not password:
            log("❌ 未设置任何账号凭证")
            sys.exit(1)
        accounts = [{"username": username, "password": password}]

    account_results = []
    for idx, cred in enumerate(accounts, start=1):
        username = cred.get("username")
        password = cred.get("password")
        if not username or not password:
            log(f"⚠️ 账号 {idx} 缺少用户名或密码，跳过")
            continue

        success = process_account(username, password, idx)
        end_utc = datetime.now(timezone.utc).astimezone(BEIJING_TZ)
        time_str = end_utc.strftime("%Y-%m-%d %H:%M:%S")

        account_results.append(
            {"username": username, "time": time_str, "success": success}
        )
        time.sleep(2)

    total = len(account_results)
    success_count = sum(1 for r in account_results if r["success"])
    fail_count = total - success_count
    success_rate = (success_count / total * 100) if total > 0 else 0

    lines = ["📨 Agentscope 多账号任务报告", ""]
    for r in account_results:
        lines.append("🖥️ 平台: Agentscope")
        lines.append(f"👤 账号: {r['username']}")
        lines.append(f"⏰ 时间: {r['time']}")
        lines.append("✅ 成功" if r["success"] else "❌ 失败")
        lines.append("")
    lines.append("📊 统计信息:")
    lines.append(f"✅ 成功: {success_count}/{total}")
    lines.append(f"📈 成功率: {success_rate:.1f}%")
    lines.append("🏁 所有账号操作已完成")
    lines.append("https://platform.agentscope.io")

    message = "\n".join(lines)
    log("📤 发送 Telegram 汇总报告...")
    send_tg(message)

    sys.exit(1 if fail_count > 0 else 0)


if __name__ == "__main__":
    try:
        run()
    except SystemExit:
        raise
    except Exception as e:
        log(f"❌ 脚本退出: {e}")
        sys.exit(1)
