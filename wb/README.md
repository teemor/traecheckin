# WorkBuddy 每日签到（云端版 / GitHub Actions）

> 当前这份副本挂在 `teemor/traecheckin` 仓库的 `wb/` 目录下，与 TRAE 签到共用同一个
> 仓库（也共用它的保活工作流）。想拆成独立仓库 `wbcheckin`，把 `wb/` 目录整体挪到
> 新仓库根目录、把 `.github/workflows/wb-checkin.yml` 里的路径去掉 `wb/` 前缀即可。

与 TRAE 云端签到完全同构：签到逻辑跑在 GitHub 机房，**本机关机、休眠、断网、
WorkBuddy 客户端没开，都不影响签到**。

```
云端 GitHub Actions（每天 4 次定时 + 可手动）
        │
        │  用 Secret 里的登录 Cookie 调服务端
        ▼
WorkBuddy 签到接口 → 先查状态 → 未签到才领取
```

---

## 零、当前状态（2026-09-18 核对）

| 项 | 状态 |
| --- | --- |
| 代码上云 | ✅ 已于 2026-09-16 14:30 推送（`wb/` + `.github/workflows/wb-checkin.yml`） |
| 定时调度 | ✅ 正常在跑（每天 4 档，Actions 页可见运行记录） |
| 凭证 Secret | ❌ **未配置** —— 这是 2026-09-16 起 6 次运行全部失败的唯一原因 |
| 签到结果 | ⏳ 待配置 `WB_AUTH` 后自动生效 |

失败签名（可用于自查）：运行 4~11 秒即 `exit code 1`，注解只有一条
「Process completed with exit code 1」而没有任何 `::notice::[账号 1] 凭证=…` 注解
→ 说明脚本在「读取环境变量」阶段就退出了，即 Secret 没配或名字拼错（大小写敏感）。

> 2026-09-18 已在 Windows 本机用真实 accessToken 跑通该脚本：
> `已签到=True 连续=3 累计=300`，`exit 0`。因此只要补上 Secret 即可闭环。

---

## 一、部署（一次性，约 5 分钟）

### 1. 代码上云（已完成）

代码已推送到 `git@github.com:teemor/traecheckin.git` 的 `wb/` 目录，
工作流是 `.github/workflows/wb-checkin.yml`，推送时会自动触发一次验证运行。

### 2. 抓取凭证（推荐用 accessToken）

**本仓库的云端脚本已确认：只需一个 accessToken 即可直连签到成功**（2026-09-18 本机实测通过）。

#### 2A. 推荐：accessToken（本机已自动抓取）

WorkBuddy 桌面客户端的 `accessToken`（JWT 形态，约 60 天有效）：
本机路径 `C:\Users\1\WorkBuddy\automation-2026-09-16-13-40-08\wb-checkin\wb_auth.json` 里的
`access_token` 字段；桌面 `wb_cloud_checkin.bat` 可自动重抓。

#### 2B. 备选：浏览器 Cookie

1. 打开 WorkBuddy 客户端，确认已登录
2. `Ctrl + Shift + I` 打开开发者工具 → Network 面板 → Filter 填 `billing`
3. 刷新一下账号 / 积分面板，点中任意一条 `billing` 请求
4. 在 **Request Headers** 里找到 `Cookie` 这一行，复制**整行值**
   （形如 `a=1; b=2; c=3`，不要只复制单个值）

### 3. 配到 GitHub Secrets

仓库 → **Settings → Secrets and variables → Actions → New repository secret**

| Secret 名 | 必填 | 说明 |
| --- | --- | --- |
| `WB_AUTH` | **推荐（二选一）** | accessToken，缺失时脚本自动补 `Bearer ` 前缀 |
| `WB_COOKIE` | 二选一 | 整串 Cookie |
| `WB_COOKIE_2` / `WB_AUTH_2` | 否 | 第 2 个账号，依次可加 `_3`、`_4`… |
| `FEISHU_WEBHOOK` | 否 | 签到结果推送到飞书群机器人 |

> 只配 `WB_AUTH` 一个就够，脚本会自己解析 JWT 并在注解里显示剩余有效天数。

### 4. 验证

推送后 `checkin.py` 变更会自动触发一次运行。进 **Actions** 页看结果：

- 绿色 + 注解 `签到成功，本次获得 X 积分` → 通了
- 绿色 + `今日已签到，跳过` → 也正常（今天已经领过）
- 红色 + `凭证已失效` → Cookie 抓错了或已过期，重抓一遍更新 Secret

---

## 二、运行策略

| 北京时间 | 说明 |
| --- | --- |
| 08:13 | 主跑 |
| 08:53 | 兜底（主跑撞风控时补） |
| 12:13 | 兜底 |
| 20:13 | 当天最后一次机会 |

- **为什么不是 0 点**：北京 0 点 = UTC 16:00，是 GitHub Actions 全球最堵的时段，
  实测延迟 2~3 小时；且 0 点各类签到脚本扎堆，风控最敏感。
  签到积分是定额发放，不是先到先得，抢头筹没有额外收益。
- **为什么不是整点**：整点排队最严重，错到 `:13 / :53` 反而更早被调度
  （同时与 TRAE 的 `:07 / :47` 错开 6 分钟，两个 workflow 不抢队列）。
- **一天跑 4 次安全吗**：安全。脚本每次先查服务端状态，已签到直接跳过，
  不会重复领取。
- **保活**：`keepalive.yml` 每月 1 日提交一个空 commit。
  GitHub 会对 60 天无活动的仓库静默停掉 schedule，停了不报错不发通知，
  全靠这个保活避免。

---

## 三、接口与幂等

| 步骤 | 接口 | 关键返回 |
| --- | --- | --- |
| 查状态 | `POST /v2/billing/meter/checkin-activity-status` | `today_checked_in`、`streak_days`、`daily_credit`、`total_credits` |
| 领取 | `POST /v2/billing/meter/daily-checkin` | `credit`、`streak_days` |

- 域名 `https://copilot.tencent.com`（可用 Secret `WB_API_BASE` 覆盖）
- `/v2` 桌面端路径不通时自动回退网页端无前缀路径，先通先赢
- 业务码：`1001` 今日已领取 / `1002` 不满足条件 / `1003` 活动已结束，均按成功处理

---

## 四、排障

| 现象 | 原因与处理 |
| --- | --- |
| `错误：缺少环境变量 WB_COOKIE` | Secret 没建或名字拼错（大小写敏感） |
| `凭证已失效（code=401/403）` | Cookie 过期，重抓一次更新 Secret |
| `状态查询失败 code=xxx` | 接口可能变更，把 Actions 日志原文发出来定位 |
| `签到失败 code=9074/429` | 风控限流，脚本已带 45s/120s/240s 退避自动重试，等下一次定时即可 |
| Actions 好久没跑了 | 看 Actions 页 schedule 是否被停用；保活工作流已内置，检查它是否也在跑 |
| 想立刻验证 | Actions → WorkBuddy 每日签到 → Run workflow |

---

## 五、安全

- Cookie / Authorization **只存在于 GitHub Secrets**，仓库里没有任何明文凭证
- 日志与注解中的凭证一律掩码（`abc…xyz(32字符)`），不会打印原文
- `state.json`、`wb_auth.json`、`.env` 已在 `.gitignore` 中排除
