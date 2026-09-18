#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 WorkBuddy 每日签到 —— GitHub Actions 云端版
-----------------------------------------------------------------------------
 为什么必须跑在云端：
   本机定时任务在「关机 / 休眠 / 断电 / 断网」时必然漏签。GitHub Actions 跑在
   云端，与本机是否开机、是否联网完全无关 —— 这才是根治漏签的手段。

 签到链路（取自 WorkBuddy 客户端内置实现）：
   ① 凭证：整串 Cookie（Secret: WB_COOKIE）或 Authorization（WB_AUTH）
   ② POST {BASE}/v2/billing/meter/checkin-activity-status  查询今日状态
        -> code:0, data:{active, today_checked_in, streak_days,
                         daily_credit, total_credits}
   ③ 未签到才 POST {BASE}/v2/billing/meter/daily-checkin    领取积分
        -> code:0, credit, streak_days
   桌面端 /v2 路径不通时自动回退网页端无前缀路径，先通先赢。

 幂等：先查服务端状态再决定要不要领，本机与云端同时开也不会重复领取。

 环境变量（GitHub 仓库 Settings > Secrets and variables > Actions）：
   WB_AUTH        （推荐，与 WB_COOKIE 二选一）客户端 accessToken，
                   JWT 形态，有效期约 60 天；缺失时自动补 Bearer 前缀。
                   实测：只配它即可直连签到成功（无需 X-User-Id 等头）。
   WB_COOKIE      （与 WB_AUTH 二选一）整串 Cookie，如 "a=1; b=2; ..."
   WB_COOKIE_2..N （选填）第 N 个账号，缺失即停止读取更多账号
   WB_AUTH_2..N   （选填）对应账号的 Authorization
   FEISHU_WEBHOOK （选填）签到结果推送到飞书群
   WB_API_BASE    （选填）接口域名，默认 https://copilot.tencent.com

 业务码：0/200 成功；1001 今日已领取；1002 不满足条件；1003 活动已结束。

 退出码：0 = 全部成功（含「今日已签到」）；1 = 有账号失败（Actions 会标红）
=============================================================================
"""

import base64
import datetime
import json
import os
import random
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("WB_API_BASE", "https://copilot.tencent.com").rstrip("/")

# 桌面端 /v2 前缀优先，网页端无前缀路径兜底
PATH_STATUS_LIST = [
    "/v2/billing/meter/checkin-activity-status",
    "/billing/meter/checkin-status",
]
PATH_CLAIM_LIST = [
    "/v2/billing/meter/daily-checkin",
    "/billing/meter/daily-checkin",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) WorkBuddy/1.0 Chrome/126.0.0.0 Safari/537.36")

CODE_OK = {0, 200}                       # 部分接口成功时不返回 code，按 HTTP 2xx 判定
CODE_AUTH_INVALID = {401, 403, 10001, 10002}
CODE_ALREADY = {1001}
CODE_NOT_ELIGIBLE = {1002}
CODE_EVENT_ENDED = {1003}
CODE_BUSY = {429, 9074}

HTTP_TIMEOUT = 20
HTTP_RETRIES = 3
BUSY_RETRIES = 3
BUSY_WAIT = (15, 30)                     # 轻量接口（状态查询）退避区间（秒）
CLAIM_RETRIES = 3
CLAIM_BACKOFF = [45, 120, 240]           # 领取接口退避（秒）


# =============================================================================
# 基础工具
# =============================================================================

def fp(value: str | None) -> str:
    """凭证掩码：注解会展示在 Actions 页面，绝不能出现明文。"""
    if not value:
        return ""
    v = str(value)
    if len(v) <= 8:
        return f"({len(v)}字符)"
    return f"{v[:3]}…{v[-3:]}({len(v)}字符)"


def annotate(level: str, message: str) -> None:
    """输出 GitHub Actions 注解：无需令牌也能在运行结果页直接看到关键信息。"""
    safe = " ".join(str(message).split())
    print(f"::{level}::{safe}")


def jwt_days_left(auth: str):
    """凭证是 JWT 时解析 exp 返回剩余天数，否则返回 None。只读 payload，不打印原文。"""
    raw = (auth or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    parts = raw.split(".")
    if len(parts) != 3:
        return None
    try:
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
        exp = int(payload.get("exp"))
    except Exception:
        return None
    return int((exp - time.time()) // 86400)


def beijing_now_str() -> str:
    """Actions 跑在 UTC，+8 换算成北京时间。"""
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def http_post(path: str, headers: dict, body: str = "{}"):
    """POST 一次，返回 (http_status, dict_body, raw_text)。"""
    url = BASE + path
    data = body.encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {}), raw
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            return e.code, (json.loads(raw) if raw.strip() else {}), raw
        except json.JSONDecodeError:
            return e.code, {}, raw
    except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, OSError) as e:
        raise RuntimeError(f"网络异常：{type(e).__name__}: {e}")
    except json.JSONDecodeError:
        return 200, {}, raw


def call_any(paths, headers, label):
    """按候选路径依次尝试，404/405 换下一个，返回 (body, 命中路径)。

    重要：401/403 必须直接判失败。实测网关（APISIX）在凭证无效时返回
    HTTP 401 + HTML 页面（不是 JSON），早期版本因为读不到 code 字段就当成
    成功，出现「假凭证也报签到成功」的假阳性 —— 这里按 HTTP 状态码先拦一道。
    """
    last_err = None
    for i, p in enumerate(paths):
        for attempt in range(1, HTTP_RETRIES + 1):
            status, data, raw = http_post(p, headers)
            code = data.get("code")

            if status in (401, 403) or code in CODE_AUTH_INVALID:
                raise RuntimeError(
                    f"凭证未通过服务端认证（HTTP {status}"
                    + (f" code={code}" if code is not None else "")
                    + "）：Cookie 无效或已过期，请重新抓取并更新 Secret")

            if status == 404 or status == 405:
                last_err = RuntimeError(f"{label} {p} 不可用（HTTP {status}）")
                break

            if code in CODE_BUSY or status == 429:
                if attempt >= BUSY_RETRIES:
                    last_err = RuntimeError(f"{label} 遭遇限流 code={code or status}")
                    break
                wait = random.randint(*BUSY_WAIT)
                print(f"  [限流] {label} code={code or status}，{wait}s 后重试")
                time.sleep(wait)
                continue

            if status >= 500:
                last_err = RuntimeError(f"{label} 服务端异常 HTTP {status}")
                if attempt >= HTTP_RETRIES:
                    break
                time.sleep(2 ** attempt)
                continue

            if status >= 400:
                last_err = RuntimeError(f"{label} 请求被拒 HTTP {status}")
                break

            return data, p
        if last_err and i < len(paths) - 1:
            print(f"  [切换] {last_err}，换下一个候选路径")
            continue
    raise last_err or RuntimeError(f"{label} 全部候选路径失败")


def headers_for(cookie: str = "", auth: str = "") -> dict:
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.workbuddy.cn",
        "Referer": "https://www.workbuddy.cn/",
    }
    if cookie:
        h["Cookie"] = cookie
    if auth:
        h["Authorization"] = auth if " " in auth else f"Bearer {auth}"
    return h


def notify_feishu(webhook: str, text: str) -> None:
    if not webhook:
        return
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
        req = urllib.request.Request(webhook, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"  [推送] 飞书通知已发送 HTTP {resp.status}")
    except Exception as e:
        print(f"  [推送] 飞书通知失败：{e}")


# =============================================================================
# 账号读取
# =============================================================================

def iter_accounts():
    """产出 (序号, cookie, auth)。账号 1 读 WB_COOKIE/WB_AUTH，其后依次 _N。"""
    def pick(n: int):
        if n == 1:
            return (os.environ.get("WB_COOKIE", "").strip(),
                    os.environ.get("WB_AUTH", "").strip())
        return (os.environ.get(f"WB_COOKIE_{n}", "").strip(),
                os.environ.get(f"WB_AUTH_{n}", "").strip())

    c, a = pick(1)
    if c or a:
        yield (1, c, a)
    n = 2
    while True:
        c, a = pick(n)
        if not (c or a):
            break
        yield (n, c, a)
        n += 1


# =============================================================================
# 单账号流程
# =============================================================================

def run_account(index: int, cookie: str, auth: str) -> tuple[bool, str]:
    """返回 (是否成功, 结果摘要)。异常一律向上抛，由 main 统一记账。"""
    name = f"账号 {index}"
    print(f"[{name}] 凭证 cookie={fp(cookie) or '未配置'} auth={fp(auth) or '未配置'}")
    annotate("notice", f"[{name}] 凭证 cookie={fp(cookie) or '未配置'} auth={fp(auth) or '未配置'}")

    # 凭证剩余有效期（JWT 才可解析）—— 提前告警，避免某天悄悄变红
    days = jwt_days_left(auth)
    if days is not None:
        print(f"[{name}] 凭证（JWT）剩余有效期：约 {days} 天")
        annotate("notice", f"[{name}] 凭证剩余有效期：约 {days} 天")
        if days < 0:
            raise RuntimeError("凭证（JWT）已过期，请重新抓取并更新 Secret WB_AUTH")
        if days <= 14:
            annotate("warning",
                     f"[{name}] 凭证将在 {days} 天后过期，请尽快重新抓取并更新 Secret WB_AUTH")

    headers = headers_for(cookie, auth)

    # --- 步骤 1：查询今日签到状态 ---
    status, path = call_any(PATH_STATUS_LIST, headers, "状态查询")
    code = status.get("code")
    if code in CODE_AUTH_INVALID:
        raise RuntimeError(f"凭证已失效（code={code}），请重新抓取 Cookie 并更新 Secret")
    if code is not None and code not in CODE_OK:
        raise RuntimeError(f"状态查询失败 code={code}：{status.get('msg') or status.get('message')}")

    data = status.get("data") or status
    already = bool(data.get("today_checked_in") or data.get("todayCheckedIn"))
    active = data.get("active", True)
    daily = data.get("daily_credit") or data.get("today_credit")
    streak = data.get("streak_days")
    total = data.get("total_credits")

    print(f"[{name}] 状态接口命中 {path}：已签到={already} 连续={streak} 累计={total}")

    if already:
        extra = f"，连续签到 {streak} 天" if streak else ""
        annotate("notice", f"[{name}] 今日已签到，跳过（未重复领取）{extra}")
        return True, f"今日已签到{extra}"
    if not active:
        annotate("notice", f"[{name}] 签到活动未开启（active=false），跳过")
        return True, "签到活动未开启，跳过"
    if daily:
        print(f"[{name}] 今日待领取：{daily} 积分")

    # --- 步骤 2：领取（带分钟级退避，每次都重新构造请求） ---
    result = {}
    for attempt in range(1, CLAIM_RETRIES + 2):
        result, path = call_any(PATH_CLAIM_LIST, headers, "签到提交")
        rcode = result.get("code")
        if rcode in CODE_OK or rcode not in CODE_BUSY:
            break
        if attempt > CLAIM_RETRIES:
            break
        wait = CLAIM_BACKOFF[min(attempt - 1, len(CLAIM_BACKOFF) - 1)]
        print(f"  [风控] 领取被拒 code={rcode}，第 {attempt}/{CLAIM_RETRIES + 1} 次，{wait}s 后重试")
        annotate("warning", f"[{name}] 领取被限流 code={rcode}，{wait}s 后重试")
        time.sleep(wait)

    rcode = result.get("code")
    if rcode in CODE_BUSY:
        raise RuntimeError(f"领取持续被限流（code={rcode}），已重试 {CLAIM_RETRIES} 次，等下一次定时再试")
    if rcode in CODE_ALREADY:
        annotate("notice", f"[{name}] 今日已领取（服务端 code=1001），跳过")
        return True, "今日已领取（1001）"
    if rcode in CODE_NOT_ELIGIBLE:
        annotate("notice", f"[{name}] 不满足签到条件（code=1002），跳过")
        return True, "不满足签到条件（1002）"
    if rcode in CODE_EVENT_ENDED:
        annotate("notice", f"[{name}] 签到活动已结束（code=1003），跳过")
        return True, "签到活动已结束（1003）"
    if rcode in CODE_AUTH_INVALID:
        raise RuntimeError(f"签到被拒：凭证失效（code={rcode}）")
    if rcode is not None and rcode not in CODE_OK and rcode not in CODE_BUSY:
        raise RuntimeError(f"签到失败 code={rcode}：{result.get('msg') or result.get('message')}")

    inner = result.get("data") or {}
    credit = result.get("credit") or inner.get("credit")
    streak = result.get("streak_days") or inner.get("streak_days") or streak
    tail = f"，本次获得 {credit} 积分" if credit else ""
    tail += f"，连续签到 {streak} 天" if streak else ""
    print(f"[{name}] 签到成功{tail}")
    annotate("notice", f"[{name}] 签到成功{tail}")
    return True, f"签到成功{tail}"


def main() -> int:
    accounts = list(iter_accounts())
    if not accounts:
        print("错误：缺少环境变量 WB_COOKIE（或 WB_AUTH）")
        print("请在仓库 Settings > Secrets and variables > Actions 中配置后重跑")
        annotate("error",
                 "缺少 Secret：本仓库尚未配置 WB_AUTH / WB_COOKIE，签到无法执行。"
                 "请到 Settings → Secrets and variables → Actions 新建 Secret「WB_AUTH」，"
                 "值为 WorkBuddy 客户端抓到的 accessToken，然后重跑本工作流")
        return 1

    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    ok_list, fail_list = [], []
    all_ok = True

    for index, cookie, auth in accounts:
        name = f"账号 {index}"
        try:
            _, summary = run_account(index, cookie, auth)
            ok_list.append(f"{name}：{summary}")
        except Exception as e:
            print(f"[{name}] 异常：{e}")
            annotate("error", f"[{name}] 签到失败：{e}")
            fail_list.append(f"{name}：{e}")
            all_ok = False

    summary = ["WorkBuddy 每日签到结果", f"时间：{beijing_now_str()}（北京时间）"]
    if ok_list:
        summary.append("成功：" + "；".join(ok_list))
    if fail_list:
        summary.append("失败：" + "；".join(fail_list) + "（请检查 Secret 是否过期）")
    notify_feishu(webhook, "\n".join(summary))

    print("全部账号完成" if all_ok else "存在失败账号")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
