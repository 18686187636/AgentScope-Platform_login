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

SHOT_DIR = os.getenv("SCREENSHOT_DIR", ".")
try:
    os.makedirs(SHOT_DIR, exist_ok=True)
except Exception:
    SHOT_DIR = "."

# ---------- 关键词 ----------
DEFAULT_DEPLOY_KEYWORDS = ["Deploy QwenPaw", "一键部署 QwenPaw", "一键部署QwenPaw", "部署"]
DEFAULT_QWEN_KEYWORDS = ["Open QWENPAW", "打开 QWENPAW", "打开QWENPAW"]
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

LOGIN_LABELS = ["登录", "Sign In", "Login", "登 录", "Sign in"]
# 装饰性按钮 class，点击它们不会提交表单
DECORATIVE_BTN_CLASSES = ["ant-btn-text", "ant-btn-link"]


def log(msg):
    ts = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")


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
        path = os.path.join(SHOT_DIR, f"{name}.png")
        page.screenshot(path=path)
        log(f"📸 截图: {path}")
    except Exception as e:
        log(f"截图失败 {name}: {e}")


def safe_wait_load(page, timeout=8000):
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout)
    except PlaywrightTimeoutError:
        pass


# ---------- 表单输入：真实键盘输入 ----------
def type_react_input(page, selector, text):
    el = page.wait_for_selector(selector, timeout=10000)
    el.click()
    try:
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
    except Exception:
        try:
            el.fill("")
        except Exception:
            pass
    page.keyboard.type(text, delay=30)
    try:
        page.keyboard.press("Tab")
    except Exception:
        pass
    page.wait_for_timeout(200)


# ---------- 勾选同意条款 ----------
def accept_terms(page):
    try:
        candidates = [
            page.locator("div:has-text('you agree') input[type='checkbox']"),
            page.locator("div:has-text('Terms of Service') input[type='checkbox']"),
            page.locator("div:has-text('Privacy Policy') input[type='checkbox']"),
            page.locator("input[type='checkbox']"),
        ]
        for loc in candidates:
            if loc.count() == 0:
                continue
            for i in range(loc.count()):
                cb = loc.nth(i)
                try:
                    if not cb.is_visible():
                        continue
                    if cb.is_checked():
                        log("ℹ️ 同意条款复选框已勾选")
                        return True
                    try:
                        cb.check(timeout=3000)
                    except Exception:
                        cb.evaluate("""
                            (el) => {
                                const s = Object.getOwnPropertyDescriptor(
                                    HTMLInputElement.prototype, 'checked'
                                ).set;
                                s.call(el, true);
                                el.dispatchEvent(new Event('click', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }
                        """)
                    if cb.is_checked():
                        log("✅ 同意条款复选框已勾选")
                        return True
                except Exception:
                    continue
        log("⚠️ 未找到同意条款复选框（平台可能改版）")
        return False
    except Exception as e:
        log(f"⚠️ 勾选条款异常: {e}")
        return False


# ---------- 等待 token ----------
def wait_for_token(page, timeout=30000):
    try:
        page.wait_for_function(
            "() => { const t = localStorage.getItem('accessToken'); return !!t && t.length > 0; }",
            timeout=timeout,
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


# ---------- 登录按钮调试 ----------
def debug_login_button(page, labels):
    for label in labels:
        try:
            btns = page.locator("button, [role='button']").filter(
                has_text=re.compile(re.escape(label), re.I)
            )
            n = btns.count()
            for i in range(n):
                b = btns.nth(i)
                try:
                    btn_type = b.get_attribute("type") or "-"
                    classes = (b.get_attribute("class") or "")[:100]
                    log(f"🔍 Login[{label}][{i}] type={btn_type} "
                        f"visible={b.is_visible()} enabled={b.is_enabled()} "
                        f"class={classes}")
                except Exception:
                    pass
        except Exception:
            continue


# ---------- 点击登录按钮（★ 核心修复） ----------
def click_login_button(page, labels):
    """
    ★ 核心修复：优先点击 type='submit' 的表单提交按钮。
    上次日志证明页面有两个 'Login' 按钮：
      [0] type=button + ant-btn-text  → 装饰性链接按钮（点它不发请求）
      [1] type=submit + ant-btn-primary + w-full → 真正的提交按钮
    因此：
      策略1：优先选择 button[type='submit']
      策略2：选择 .ant-btn-primary 主按钮
      策略3：兜底遍历，排除 ant-btn-text / ant-btn-link 装饰样式
    """
    # 策略1：type='submit'（最明确）
    try:
        submit_btns = page.locator("button[type='submit']")
        n = submit_btns.count()
        if n > 0:
            log(f"🎯 找到 {n} 个 type=submit 按钮")
        for i in range(n):
            b = submit_btns.nth(i)
            try:
                if not b.is_visible() or not b.is_enabled():
                    continue
                text = (b.inner_text() or "").strip()
                try:
                    page.wait_for_function(
                        "(el) => el && !el.disabled",
                        arg=b.element_handle(),
                        timeout=3000,
                    )
                except Exception:
                    pass
                b.click(timeout=5000)
                log(f"✅ 已点击 submit 登录按钮 '{text[:40]}' [type=submit][{i}]")
                return True
            except Exception as e:
                log(f"submit 按钮[{i}] 点击失败: {e}")
                continue
    except Exception as e:
        log(f"submit 按钮查找异常: {e}")

    # 策略2：ant-btn-primary 主按钮
    try:
        primary_btns = page.locator("button.ant-btn-primary").filter(
            has_text=re.compile(r"登录|Sign In|Login|登 录", re.I)
        )
        if primary_btns.count() > 0 and primary_btns.first.is_visible():
            primary_btns.first.click(timeout=5000)
            log("✅ 已点击 ant-btn-primary 主按钮")
            return True
    except Exception as e:
        log(f"ant-btn-primary 查找异常: {e}")

    # 策略3：兜底，但排除装饰性按钮
    log("⚠️ 未找到 type=submit / ant-btn-primary，进入兜底遍历")
    for label in labels:
        try:
            btns = page.locator("button, [role='button']").filter(
                has_text=re.compile(re.escape(label), re.I)
            )
            n = btns.count()
            for i in range(n):
                b = btns.nth(i)
                try:
                    if not b.is_visible() or not b.is_enabled():
                        continue
                    classes = b.get_attribute("class") or ""
                    if any(c in classes for c in DECORATIVE_BTN_CLASSES):
                        log(f"⏭️ 跳过装饰性按钮: '{label}'[{i}]")
                        continue
                    b.click(timeout=5000)
                    log(f"✅ 已点击登录按钮 '{label}'[{i}]")
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


# ---------- 通用查找 / 点击 ----------
def find_by_keywords(page, keywords, total_timeout=60000, skip_visible_check=False):
    start = time.time()
    selectors = [
        "button", "a[role='button']", "[role='button']", "a",
        "input[type='submit']", "input[type='button']",
    ]
    while (time.time() - start) * 1000 < total_timeout:
        for sel in selectors:
            try:
                elements = page.query_selector_all(sel)
            except Exception:
                continue
            for el in elements:
                try:
                    if not skip_visible_check:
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
                            return el, text
                except Exception:
                    continue
        time.sleep(1)
    return None, None


def click_by_keywords(page, keywords, total_timeout=60000):
    el, text = find_by_keywords(page, keywords, total_timeout=total_timeout)
    if el is None:
        log(f"❌ 在 {total_timeout}ms 内未找到包含关键词的按钮：{keywords}")
        return None
    log(f"✅ 命中关键词 → '{text[:60]}'")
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
            el.evaluate("e => e.click()")
            log("✅ JS 点击成功")
            return text
        except Exception as e2:
            log(f"JS 点击也失败: {e2}")
            return None


def has_visible_button(page, keywords):
    for sel in ["button", "a[role='button']", "[role='button']", "a"]:
        try:
            for el in page.query_selector_all(sel):
                try:
                    if not el.is_visible():
                        continue
                    t = (el.text_content() or "").strip()
                    if 0 < len(t) <= 60 and any(k.lower() in t.lower() for k in keywords):
                        return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


# ---------- 关闭弹窗 ----------
def dismiss_popups(page, keywords=None, max_clicks=8, interval=0.6):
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


# ---------- 登录主流程 ----------
def do_login(page, username, password, account_index):
    log(f"🌐 访问登录页面: {LOGIN_URL}")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
    safe_wait_load(page, 8000)
    page.wait_for_timeout(1500)
    screenshot(page, f"01_login_{account_index}")

    token_exists = page.evaluate(
        "() => { const t = localStorage.getItem('accessToken'); return !!t && t.length > 0; }"
    )
    if token_exists:
        log("ℹ️ 已检测到 accessToken，跳过登录")
        return True

    try:
        page.wait_for_selector("#account", state="visible", timeout=10000)
        page.wait_for_function(
            "() => { const el = document.querySelector('#account'); return el && !el.disabled; }",
            timeout=5000,
        )
    except Exception:
        pass

    # 填表
    log("📝 填写登录表单（真实键盘输入）...")
    type_react_input(page, "#account", username)
    log("✅ 已填写邮箱")
    type_react_input(page, "#password", password)
    log("✅ 已填写密码")
    screenshot(page, f"02_filled_{account_index}")

    # 勾选条款
    log("☑️ 勾选同意条款...")
    accept_terms(page)
    screenshot(page, f"03_terms_accepted_{account_index}")

    # 调试打印
    debug_login_button(page, LOGIN_LABELS)

    # 收集所有 POST 请求用于诊断
    post_urls = []
    def _on_request(req):
        if req.method == "POST":
            post_urls.append(req.url)
    page.on("request", _on_request)

    # 点击 + 监听 auth/login
    log("🖱️ 点击登录按钮（监听 POST 登录请求）...")
    clicked_btn = False
    req_sent = False
    try:
        with page.expect_request(
            lambda req: "auth/login" in req.url.lower() and req.method == "POST",
            timeout=25000,
        ) as req_info:
            clicked_btn = click_login_button(page, LOGIN_LABELS)
            if not clicked_btn:
                log("⚠️ 未找到登录按钮，回退 Enter 提交")
                try:
                    page.locator("#password").press("Enter")
                except Exception as e:
                    log(f"Enter 提交失败: {e}")
        req_sent = True
        log("✅ 登录请求已发出: POST .../auth/login")
        try:
            resp = req_info.value.response()
            if resp is not None:
                log(f"📡 登录响应状态: {resp.status}")
                if resp.status != 200:
                    try:
                        log(f"❌ 响应体: {resp.text()[:300]}")
                    except Exception:
                        pass
            else:
                log("⚠️ 响应对象为空")
        except Exception as e:
            log(f"⚠️ 获取响应失败: {e}")
    except PlaywrightTimeoutError:
        log("❌ 点击后 25s 内未检测到 POST .../auth/login")
        if not clicked_btn:
            log("   诊断：未找到/点击到登录按钮")
        else:
            log("   诊断：已点击按钮，但未发出 auth/login 请求")
        if post_urls:
            log(f"🔍 点击期间发出的 POST: {post_urls[-5:]}")
        else:
            log("🔍 点击期间未发出任何 POST 请求")
        screenshot(page, f"04b_no_request_{account_index}")

    if req_sent:
        log("⏳ 等待 accessToken 写入 localStorage...")
        if wait_for_token(page, timeout=30000):
            return True
        try:
            keys = page.evaluate("() => Object.keys(localStorage)")
            log(f"🔍 localStorage keys: {keys}")
        except Exception:
            keys = None
        screenshot(page, f"05_login_failed_{account_index}")
        raise RuntimeError(f"账号 {account_index} 登录后 token 未出现，localStorage keys={keys}")
    else:
        screenshot(page, f"05_login_failed_{account_index}")
        raise RuntimeError(f"账号 {account_index} 点击 Login 未发出 auth/login 请求")


# ---------- 处理单个账号 ----------
def process_account(username, password, account_index):
    log(f"--- 开始处理账号 {account_index}: {username} ---")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1280, "height": 720})
        page = context.new_page()
        try:
            do_login(page, username, password, account_index)
            log(f"✅ 账号 {account_index} 登录成功")
            screenshot(page, f"06_logged_in_{account_index}")
            page.wait_for_timeout(1500)

            log(f"🔔 关闭可能的弹窗（关键词：{NOTIFICATION_KEYWORDS}）")
            dismiss_popups(page)
            screenshot(page, f"06b_after_dismiss_{account_index}")

            if "/deploy" not in page.url and ("/plugin" in page.url or "/agent/" in page.url):
                log(f"⚠️ 当前不在预期页 {page.url}，返回首页")
                page.goto("https://platform.agentscope.io/", wait_until="domcontentloaded")
                safe_wait_load(page, 5000)
                page.wait_for_timeout(1500)
                dismiss_popups(page)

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

            if has_visible_button(page, DEPLOY_KEYWORDS):
                retry = click_by_keywords(page, DEPLOY_KEYWORDS, total_timeout=8000)
                if retry:
                    log(f"✅ 部署页二次点击 '{retry[:40]}'")
                    page.wait_for_timeout(3000)
                    dismiss_popups(page)

            log("⏳ 等待部署就绪（最多 60 秒）...")
            ready = False
            for wait_i in range(12):
                page.wait_for_timeout(5000)
                dismiss_popups(page)
                if has_visible_button(page, QWEN_KEYWORDS):
                    log(f"✅ QWENPaw 按钮已就绪（等待 {5 * (wait_i + 1)}s）")
                    ready = True
                    break
                log(f"⏳ 等待中 ({wait_i + 1}/12)")
            if not ready:
                log("⚠️ 60s 内 QWENPaw 按钮未出现，仍尝试点击")

            log(f"🔍 查找 QWENPaw 按钮（关键词：{QWEN_KEYWORDS}）")
            el, qwen_text = find_by_keywords(page, QWEN_KEYWORDS, total_timeout=60000)
            if el is None:
                raise RuntimeError(f"账号 {account_index} 未找到 QWENPaw 按钮")
            log(f"✅ 找到 QWENPaw 按钮 '{qwen_text[:40]}'")

            try:
                with context.expect_page(timeout=15000) as new_page_info:
                    try:
                        el.scroll_into_view_if_needed(timeout=1000)
                    except Exception:
                        pass
                    try:
                        el.click(timeout=3000)
                    except Exception:
                        el.evaluate("e => e.click()")
                new_page = new_page_info.value
                safe_wait_load(new_page, 10000)
                log("✅ 新页面（QwenPaw）已加载")
                screenshot(new_page, f"09_qwen_newpage_{account_index}")
                try:
                    new_page.close()
                except Exception:
                    pass
            except PlaywrightTimeoutError:
                log("ℹ️ 未检测到新页面，可能在当前页打开")
                safe_wait_load(page, 8000)
                screenshot(page, f"09_qwen_currentpage_{account_index}")

            log(f"🎉 账号 {account_index} 处理成功")
            return True, None

        except Exception as e:
            log(f"❌ 账号 {account_index} 异常: {e}")
            try:
                screenshot(page, f"error_{account_index}")
            except Exception:
                pass
            return False, str(e)
        finally:
            try:
                browser.close()
            except Exception:
                pass


# ---------- 主流程 ----------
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

        success, err = process_account(username, password, idx)
        end_utc = datetime.now(timezone.utc).astimezone(BEIJING_TZ)
        time_str = end_utc.strftime("%Y-%m-%d %H:%M:%S")

        account_results.append(
            {"username": username, "time": time_str, "success": success, "error": err}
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
        if not r["success"] and r.get("error"):
            lines.append(f"💬 原因: {r['error'][:150]}")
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
