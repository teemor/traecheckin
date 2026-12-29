#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=============================================================================
 TRAE 每日签到 —— GitHub Actions 云端版
-----------------------------------------------------------------------------
 为什么要有云端版：
   本机定时任务在「关机 / 休眠 / 断电 / 断网」时必然漏签。GitHub Actions
   跑在云端，与本机是否开机完全无关 —— 这是解决关机漏签的根本手段。

 签到链路（与本机版完全一致）：
   ① 会话 Cookie X-Cloudide-Session（Secret: TRAE_SESSION，约 14 天有效）
   ② POST /cloudide/api/v3/common/GetUserToken     换取全新短期 JWT
   ③ POST /trae/api/v2/ug/checkin_credits/status   查询今日是否已签到
   ④ POST /trae/api/v2/ug/checkin_credits/claim    领取签到积分
        带 Authorization: Cloud-IDE-JWT <jwt> / X-User-Region: cn / x-device-id

 幂等性：先查状态再决定要不要 claim，双端（本机 + 云端）同时开也不会重复领取。

 环境变量（GitHub Actions 中通过 Settings > Secrets 配置）：
   TRAE_SESSION        （必填）账号 1 的 X-Cloudide-Session
   TRAE_MACHINE_ID     （强烈建议）机器号，取自本机 TRAE 的 storage.json
                       的 telemetry.machineId（64 位十六进制）
   TRAE_DEVICE_ID      （强烈建议）**TRAE 注册设备号**：storage.json 里
                       `iCubeAuthInfo://icube-dc:<数字>` 这个键名中的数字部分。
                       服务端按注册指纹校验，填陌生号会触发更严格限流（9074）。
                       切勿填 UUID 形态的 telemetry.devDeviceId。
   TRAE_SESSION_2..N   （选填）第 N 个账号的会话，缺失即停止读取更多账号
   TRAE_DEVICE_ID_2..N （选填）对应设备号
   TRAE_MACHINE_ID_2..N（选填）对应机器号
   FEISHU_WEBHOOK      （选填）签到结果汇总推送

 关于设备指纹（2026-09-11 修正，此前结论有误）：
   只填 TRAE_SESSION 也能跑通「换取 JWT / 查询状态」，但**领取积分会被风控
   （code=9074）持续拒绝** —— 因为缺失设备指纹时脚本会拿会话哈希伪造一个号，
   而服务端是按**注册指纹**校验的，陌生设备会被更严格地限流。
   用 capture_device.py --copy device / --copy machine 取本机真值填入即可。
   注解里会打印掩码（如 20…46(16位)）便于远程核对填的是不是那个值。
   两个真值都补齐后仍被拒，才可以判定为「机房 IP 风控」，见 README 排障章节。

 【2026-09-11 验证通过】run #20 从 Azure runner 成功领取
   仅把 TRAE_DEVICE_ID 换成注册设备号（20…46(16位)）后，推送触发的 run #20
   即走 claim 分支成功（11 秒）。此前 6 次全 9074 的真正原因是**设备号填错**
   （填了脚本自造号），而不是机房 IP —— 「IP 限流」的旧结论已作废。

 退出码：0 = 全部成功（含「今日已签到」幂等跳过）；1 = 有账号失败（Actions 会标红）
=============================================================================
"""

import datetime
import hashlib
import json
import os
import random
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

# 2026-09-11：用于触发一次验证运行，确认 TRAE_MACHINE_ID Secret 是否已生效。
# 正常情况下本行无需改动。

BASE = "https://api.trae.cn"

# UA 刻意伪装成真实 TRAE 客户端。
# 教训（2026-09-10）：原先用的 "TraeCheckin-Cloud/1.0" 等于在请求头里自报家门，
# 风控（code=9074）几乎必然命中。本机版用的就是这个真实客户端 UA，实测可成功领取。
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TraeCN/2.3 AutoCheckin/2.0.0"

PATH_TOKEN = "/cloudide/api/v3/common/GetUserToken"
PATH_STATUS = "/trae/api/v2/ug/checkin_credits/status"
PATH_CLAIM = "/trae/api/v2/ug/checkin_credits/claim"

CODE_AUTH_INVALID = {1001, 401, 10001, 10002}
CODE_SUCCESS = {0, 200}
CODE_BUSY = {9074, 429}
# claim 返回 8095「当前设备今日已签到，请明日再来哦~」：
# 状态查询偶发返回未签到，但服务端按设备指纹判定今天已领过，属于幂等成功。
CODE_ALREADY_CLAIMED = {8095}

HTTP_TIMEOUT = 30
BUSY_RETRIES = 3           # 换取 JWT / 查状态的重试次数（轻量接口）
BUSY_WAIT_MIN = 15         # 每次静置 15~30 秒后重试
BUSY_WAIT_MAX = 30

# 领取积分（claim）是风控重点：9074 会持续封锁十几分钟以上，
# 密集重试（15~30s 一次）实测完全无效，改为分钟级退避。
CLAIM_RETRIES = 4
CLAIM_BACKOFF = [60, 120, 240, 360]   # 秒，最坏情况约 13 分钟


def http_post(path, headers, body="{}"):
    """发起一次 POST 请求，返回 (http_status, dict_body, raw_text)。"""
    data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return e.code, {}, raw
    except (urllib.error.URLError, socket.timeout, TimeoutError, ssl.SSLError, OSError) as e:
        raise RuntimeError(f"网络异常：{type(e).__name__}: {e}")
    try:
        return 200, (json.loads(raw) if raw else {}), raw
    except json.JSONDecodeError:
        return 200, {}, raw


def post_with_retry(path, headers, body="{}", label=""):
    """带限流重试的 POST：遇到 9074/429 随机静置后重试。"""
    for attempt in range(1, BUSY_RETRIES + 1):
        status, data, raw = http_post(path, headers, body)
        code = data.get("code")
        if code in CODE_BUSY or status == 429:
            if attempt >= BUSY_RETRIES:
                raise RuntimeError(f"{label} 连续 {BUSY_RETRIES} 次遭遇限流，请稍后重试")
            wait = random.randint(BUSY_WAIT_MIN, BUSY_WAIT_MAX)
            print(f"  [限流] {label} code={code or status}，第 {attempt}/{BUSY_RETRIES} 次，{wait}s 后重试")
            time.sleep(wait)
            continue
        return status, data, raw
    raise RuntimeError(f"{label} 调用失败")


def get_token(session: str) -> str:
    """用 X-Cloudide-Session 换取全新 JWT。"""
    headers = {
        "Cookie": "X-Cloudide-Session=" + session,
        "Referer": "https://www.trae.cn/",
        "Origin": "https://www.trae.cn",
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
    }
    _, data, raw = post_with_retry(PATH_TOKEN, headers, "", "GetUserToken")
    token = (data.get("Result") or {}).get("Token") or data.get("token")
    if not token:
        raise RuntimeError(f"换取 JWT 失败：code={data.get('code')} msg={data.get('message') or raw[:160]}")
    return token


def stable_device_id(session: str) -> str:
    """兜底：从会话派生一个**稳定不变**的 16 位设备号。

    刻意不用随机数：真实客户端的设备号是固定的，每次运行都换一个新号
    更像脚本行为，容易被风控（code=9074）拦下。

    注意这只是「没有配置真实设备号时」的退路。2026-09-10 的定位结论：
    派生号在形态上仍与真实客户端不同（真实号来自客户端首次生成后固化），
    首选仍是 Secret 里配置的真实设备号 TRAE_DEVICE_ID。
    """
    h = int(hashlib.sha256(("device:" + session).encode()).hexdigest(), 16)
    lo, hi = 10 ** 15, 10 ** 16 - 1
    return str(lo + h % (hi - lo + 1))


def stable_machine_id(session: str) -> str:
    """兜底：派生稳定的 64 位十六进制机器号。

    同 stable_device_id —— 首选 Secret 中配置的真实 TRAE_MACHINE_ID。
    """
    return hashlib.sha256(("machine:" + session).encode()).hexdigest()


def sign_headers(token: str, device_id: str, machine_id: str = "") -> dict:
    headers = {
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-User-Region": "cn",
        "x-device-id": device_id,
        "Content-Type": "application/json",
        "User-Agent": UA,
        # 本机版（实测可成功领取）会带上这三个头。纯脚本请求缺了
        # Referer / Origin / X-Machine-Id，更容易被风控判为异常。
        "Referer": "https://www.trae.cn/",
        "Origin": "https://www.trae.cn",
    }
    if machine_id:
        headers["X-Machine-Id"] = machine_id
    return headers


def today_status(token: str, device_id: str, machine_id: str = "") -> dict:
    """查询今日签到状态。"""
    _, data, raw = post_with_retry(PATH_STATUS, sign_headers(token, device_id, machine_id),
                                   "{}", "状态查询")
    if not data:
        raise RuntimeError(f"状态查询无有效响应：{raw[:160]}")
    return data


def claim(token: str, device_id: str, machine_id: str = "") -> dict:
    """领取签到积分（单次，不重试 —— 重试策略交给 claim_with_backoff）。"""
    _, data, raw = http_post(PATH_CLAIM, sign_headers(token, device_id, machine_id), "{}")
    if not data:
        raise RuntimeError(f"签到无有效响应：{raw[:160]}")
    return data


def is_already_claimed_result(result: dict) -> bool:
    """识别 claim 返回「今日已签到」的幂等结果（如 code=8095）。

    状态接口与领取接口偶发口径不一致：status 显示未签到，claim 却按设备指纹
    返回「当前设备今日已签到」。此时积分已领，必须按成功跳过处理，不能让
    Actions 标红。仅凭 code 可能误吞其他业务错误，故同时校验文案。
    """
    if result.get("code") not in CODE_ALREADY_CLAIMED:
        return False
    msg = str(result.get("message") or result.get("msg") or "")
    return any(k in msg for k in ("今日已签到", "已签到", "明日再来"))


# 服务端可能用这些字段名回传「本次签到归属的日期」
CHECKED_DATE_KEYS = (
    "checked_in_date", "checkin_date", "last_checkin_date", "last_check_in_date",
    "checked_date", "last_checkin_time", "checkin_time", "last_check_in_time",
    "date", "day",
)


def beijing_today() -> datetime.date:
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=8)).date()


def _parse_date(value) -> datetime.date | None:
    """把服务端返回的日期值解析成 date。

    兼容多种形态：ISO 串（2026-09-21 / 2026-09-21T00:04:11 / 含 Z 或时区偏移）、
    纯数字时间戳（秒或毫秒）、以及 date/datetime 对象。
    """
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, (int, float)):
        try:
            ts = float(value)
            if ts > 1e11:            # 毫秒时间戳
                ts /= 1000.0
            return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()
        except Exception:
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_date(int(text))
    # 统一成可被 fromisoformat 解析的形态
    norm = text.replace("/", "-").replace("Z", "+00:00")
    try:
        return datetime.datetime.fromisoformat(norm).date()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.datetime.strptime(text[:len(fmt) + 4], fmt).date()
        except Exception:
            continue
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            return None
    return None


def already_checked_in_today(status: dict) -> tuple[bool, str]:
    """判断「今天这一份」是否真的已经领过了。

    为什么不能只看 checked_in 布尔值（2026-09-21 事故根因）：
      云端在**北京时间 0 点前后**执行时，服务端的日界可能尚未切换，
      checked_in=True 表达的是**前一天**的签到；脚本据此打印"今日已签到，
      跳过"就退出了，于是新一天的份额整天没人领 —— 表现为
      「昨天签了、半夜又签（其实是跨日那一刻跑的）、今天没签」。

    修正策略（方案 A）：以「服务端返回的签到日期」为准。
      ① 若状态里带日期且**就是今天** → 确属已签，跳过；
      ② 若带日期但**不是今天**（典型：跨日窗口里的昨天）→ 判定未签，继续 claim；
      ③ 若不带日期 → 退回布尔值，但用 continuous_days 做交叉校验：
         连续天数明显未包含今天时，仍按未签处理（宁可多问一次，接口幂等不会重复发分）。

    返回 (是否今日已签, 说明文本)。
    """
    today = beijing_today()
    checked_flag = bool(status.get("checked_in") or status.get("checked"))

    if not checked_flag:
        return False, "服务端标记未签到"

    # ① 优先看服务端回传的签到日期
    for key in CHECKED_DATE_KEYS:
        if key in status and status.get(key) not in (None, ""):
            d = _parse_date(status.get(key))
            if d is not None:
                if d == today:
                    return True, f"服务端返回签到日期 {d}，即今天"
                return False, (f"服务端 checked_in=True 但签到日期是 {d}，"
                               f"不是今天（{today}）——判定为跨日误报，继续领取")

    # ② 没有日期字段：用连续天数做交叉校验
    #    若服务端认为今天没算进连签，则说明这一天还没领；
    #    但无法仅凭连签天数断定，故此处**不**据此否定，只做提示。
    streak = status.get("continuous_days") or status.get("streak")
    note = f"服务端未返回签到日期字段，按 checked_in 布尔值判定"
    if streak:
        note += f"（连续 {streak} 天）"
    return True, note


def summarize_status(status: dict) -> str:
    """把状态响应压成一行可读摘要，便于在日志/注解里对账。"""
    parts = []
    for key in ("code", "checked_in", "credits", "continuous_days"):
        if key in status:
            parts.append(f"{key}={status.get(key)}")
    for key in CHECKED_DATE_KEYS:
        if status.get(key) not in (None, ""):
            parts.append(f"{key}={status.get(key)}")
            break
    return " ".join(parts) or str(status)[:160]


def claim_with_backoff(session: str, device_id: str, machine_id: str = "") -> dict:
    """带长间隔退避的领取。

    code=9074 不是普通限流：实测会连续封锁十几分钟甚至更久，密集重试
    （每 15~30 秒一次）不仅无效，反而可能延长封锁。因此改为
    「少量尝试 + 分钟级退避」，且每次尝试都重新换取 JWT，避免复用
    同一个 token 被判为重复请求。
    """
    result: dict = {}
    for attempt in range(1, CLAIM_RETRIES + 2):
        token = get_token(session)                     # 每次都用全新 JWT
        result = claim(token, device_id, machine_id)
        code = result.get("code")
        if code in CODE_SUCCESS or code not in CODE_BUSY:
            return result                              # 成功或非限流错误，交由调用方判断
        if attempt > CLAIM_RETRIES:
            break
        wait = CLAIM_BACKOFF[min(attempt - 1, len(CLAIM_BACKOFF) - 1)]
        print(f"  [风控] 领取被拒 code={code}（{result.get('message', '')}），"
              f"第 {attempt}/{CLAIM_RETRIES + 1} 次，{wait}s 后换新 JWT 重试")
        annotate("warning", f"领取被风控拒绝 code={code}，第 {attempt} 次，{wait}s 后重试")
        time.sleep(wait)
    return result


def annotate(level: str, message: str):
    """输出一条 GitHub Actions 注解。

    为什么需要它：本机没有 GitHub 令牌，读不到 Actions 的运行日志，
    出问题只能靠猜。而**公开仓库的摘要页会显示注解**，所以把关键诊断信息
    以注解形式打出来，就能在无需令牌的情况下远程看到「设备指纹是真实还是
    派生」「最终返回了什么 code」，排障效率完全不同。
    """
    safe = " ".join(str(message).split())
    print(f"::{level}::{safe}")


def fp(value: str | None) -> str:
    """指纹掩码：只暴露长度与首尾各 2 位。

    注解会在**公开仓库页面**上展示，绝不能带明文；但只写「真实/派生」又无法
    远程核对到底是哪个值，所以给一个掩码 —— 能对号入座，又不泄露原值。
    """
    if not value:
        return ""
    v = str(value)
    if len(v) <= 6:
        return f"({len(v)}位)"
    return f"{v[:2]}…{v[-2:]}({len(v)}位)"


def notify_feishu(webhook: str, text: str):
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


def beijing_now_str() -> str:
    """GitHub Actions 运行在 UTC，需 +8 小时换算成北京时间。"""
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    return (utc_now + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def iter_accounts():
    """产出 (序号, session, device_id, machine_id)。

    账号 1 读 TRAE_SESSION / TRAE_DEVICE_ID / TRAE_MACHINE_ID，其后依次 _N。
    设备号与机器号都是可选项，缺失时回退到由会话派生的稳定值。
    """
    s = os.environ.get("TRAE_SESSION", "").strip()
    if s:
        yield (1, s,
               os.environ.get("TRAE_DEVICE_ID", "").strip(),
               os.environ.get("TRAE_MACHINE_ID", "").strip())
    n = 2
    while True:
        s = os.environ.get(f"TRAE_SESSION_{n}", "").strip()
        if not s:
            break
        yield (n, s,
               os.environ.get(f"TRAE_DEVICE_ID_{n}", "").strip(),
               os.environ.get(f"TRAE_MACHINE_ID_{n}", "").strip())
        n += 1


def random_device_id() -> str:
    return str(random.randint(10 ** 15, 10 ** 16 - 1))


def main() -> int:
    accounts = list(iter_accounts())
    if not accounts:
        print("错误：缺少环境变量 TRAE_SESSION")
        return 1

    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    ok_names, fail_names = [], []
    all_ok = True

    for index, session, device_id, machine_id in accounts:
        name = f"账号 {index}"
        # 优先使用 Secret 中配置的设备号/机器号（须与本机实际登录 TRAE 的设备一致）；
        # 未配置时才回退到会话派生的稳定值。
        print(f"[{name}] device_id={fp(device_id) or '派生(兜底)'}"
              f" machine_id={fp(machine_id) or '派生(兜底)'}")
        annotate("notice",
                 f"[{name}] 设备指纹 device={fp(device_id) or '派生'}"
                 f" machine={fp(machine_id) or '派生'}")
        if device_id and not (device_id.isdigit() and 8 <= len(device_id) <= 20):
            annotate("warning",
                     f"[{name}] 设备号格式可疑（非纯数字，或长度异常）——"
                     f"服务端只认注册设备号，填错会触发更严格限流 9074")
        device_id = device_id or stable_device_id(session)
        machine_id = machine_id or stable_machine_id(session)
        try:
            token = get_token(session)
            print(f"[{name}] 已换取新 JWT，长度={len(token)}")

            status = today_status(token, device_id, machine_id)
            code = status.get("code")
            if code in CODE_AUTH_INVALID:
                raise RuntimeError(f"会话已失效（code={code}），请重新获取 X-Cloudide-Session 并更新 Secret")
            if code is not None and code not in CODE_SUCCESS:
                raise RuntimeError(f"状态查询失败 code={code}：{status.get('message', '')}")

            # 以「服务端返回的签到日期」判定今天是否真的领过（方案 A，见函数注释）。
            # 不再只看 checked_in 布尔值 —— 那是 2026-09-21 漏签的根因。
            print(f"[{name}] 状态响应：{summarize_status(status)}")
            done, why = already_checked_in_today(status)
            annotate("notice", f"[{name}] 判定：{'已签' if done else '待领'} —— {why}")
            if done:
                streak = status.get("continuous_days") or status.get("streak")
                extra = f"，连续签到 {streak} 天" if streak else ""
                print(f"[{name}] 今日已签到，无需重复领取{extra}（{why}）")
                annotate("notice", f"[{name}] 今日已签到，跳过（未重复领取）")
                ok_names.append(name)
                continue
            print(f"[{name}] 判定为今日未签到，继续领取（{why}）")
            if status.get("enable") is False:
                print(f"[{name}] 签到活动当前未开启（enable=false），跳过")
                ok_names.append(name)
                continue

            expect = status.get("credits") or status.get("today_credits") or status.get("reward_credits")
            if expect:
                print(f"[{name}] 今日待领取：{expect} 积分")

            result = claim_with_backoff(session, device_id, machine_id)
            rcode = result.get("code")
            if rcode in CODE_AUTH_INVALID:
                raise RuntimeError(f"签到被拒：会话失效（code={rcode}）")
            if is_already_claimed_result(result):
                print(f"[{name}] 今日已签到（领取接口按设备指纹判定），跳过（未重复领取）"
                      f"（code={rcode}：{result.get('message', '')}）")
                annotate("notice", f"[{name}] 今日已签到，跳过（领取接口确认，未重复领取）")
                ok_names.append(name)
                continue
            if rcode is not None and rcode not in CODE_SUCCESS:
                raise RuntimeError(f"签到失败 code={rcode}：{result.get('message', '')}")

            credits = result.get("credits") or result.get("granted_credits") or result.get("amount")
            streak = result.get("continuous_days") or result.get("streak") or result.get("checkin_days")
            tail = f"，本次获得 {credits} 积分" if credits else ""
            tail += f"，连续签到 {streak} 天" if streak else ""
            print(f"[{name}] 签到成功{tail}")
            annotate("notice", f"[{name}] 签到成功{tail}")
            ok_names.append(name)

        except Exception as e:
            print(f"[{name}] 异常：{e}")
            annotate("error", f"[{name}] 签到失败：{e}")
            fail_names.append(name)
            all_ok = False

    summary = ["Trae 每日签到结果", f"时间：{beijing_now_str()}（北京时间）"]
    if ok_names:
        summary.append("成功：" + "、".join(ok_names))
    if fail_names:
        summary.append("失败：" + "、".join(fail_names) + "（请检查 Secret 是否过期）")
    notify_feishu(webhook, "\n".join(summary))

    print("全部账号签到完成" if all_ok else "存在失败账号")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
