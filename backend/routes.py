"""REST 接口层：路由表 + 各功能模块的读写逻辑。

约定：
- 处理函数返回 dict 即为 200，返回 (状态码, dict) 可自定义状态码；
- 出错时抛出 ApiError，由 app.py 统一转成 JSON；
- 所有业务接口都要求登录，数据按 user_id 隔离。
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

from . import ai, asr, auth, db, guidelines, mailer, telemetry, validator
from .errors import ApiError

# ==========================================================
# 路由注册与分发
# ==========================================================
ROUTES = []


def route(method, pattern, auth_required=True):
    """把一个处理函数注册到 方法 + 路径模板 上。"""

    def decorator(func):
        ROUTES.append((method.upper(), pattern, auth_required, func))
        return func

    return decorator


def split_path(path):
    return [part for part in path.strip("/").split("/") if part]


def match_path(pattern, parts):
    pattern_parts = split_path(pattern)
    if len(pattern_parts) != len(parts):
        return None
    params = {}
    for expected, actual in zip(pattern_parts, parts):
        if expected.startswith("<") and expected.endswith(">"):
            params[expected[1:-1]] = actual
        elif expected != actual:
            return None
    return params


class Context:
    """一次请求的上下文。"""

    def __init__(self, conn, user, token, body, query, params, raw_body, headers):
        self.conn = conn
        self.user = user
        self.token = token
        self.body = body if isinstance(body, dict) else {}
        self.query = query
        self.params = params
        self.raw_body = raw_body
        self.headers = headers

    @property
    def user_id(self):
        return self.user["id"]


def dispatch(conn, method, path, *, user=None, token=None, body=None, query=None,
             raw_body=b"", headers=None):
    parts = split_path(path)
    matched_path = False

    for route_method, pattern, auth_required, handler in ROUTES:
        params = match_path(pattern, parts)
        if params is None:
            continue
        matched_path = True
        if route_method != method:
            continue
        if auth_required and user is None:
            raise ApiError(401, "请先登录", "unauthorized")

        ctx = Context(conn, user, token, body, query or {}, params, raw_body, headers or {})
        result = handler(ctx)
        if isinstance(result, tuple):
            return result
        return 200, result

    if matched_path:
        raise ApiError(405, "该接口不支持此请求方法", "method_not_allowed")
    raise ApiError(404, "接口不存在", "not_found")


# ==========================================================
# 参数解析小工具
# ==========================================================

def to_float(value, name, minimum=None, maximum=None, default=None):
    if value is None or value == "":
        if default is not None:
            return default
        raise ApiError(400, "缺少参数：%s" % name)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ApiError(400, "参数 %s 必须是数字" % name)
    if minimum is not None and number < minimum:
        raise ApiError(400, "参数 %s 不能小于 %s" % (name, minimum))
    if maximum is not None and number > maximum:
        raise ApiError(400, "参数 %s 不能大于 %s" % (name, maximum))
    return number


def to_int(value, name, minimum=None, maximum=None, default=None):
    number = to_float(value, name, minimum, maximum, default)
    return int(round(number))


def to_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).lower() in ("1", "true", "yes", "on")


def clean_text(value, name, max_length=200, required=False):
    text = str(value or "").strip()
    if required and not text:
        raise ApiError(400, "缺少参数：%s" % name)
    if len(text) > max_length:
        raise ApiError(400, "参数 %s 不能超过 %d 个字符" % (name, max_length))
    return text


DATE_FORMATS = ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S")


def clean_date(value, name="date", default=None):
    if value in (None, ""):
        if default is not None:
            return default
        raise ApiError(400, "缺少参数：%s" % name)
    text = str(value).strip()
    for fmt in DATE_FORMATS:
        try:
            datetime.strptime(text, fmt)
            return text
        except ValueError:
            continue
    raise ApiError(400, "参数 %s 的日期格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM" % name)


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def clean_email(value, required=False):
    """校验并规范化邮箱；未填写且非必填时返回空字符串。"""
    text = str(value or "").strip().lower()
    if not text:
        if required:
            raise ApiError(400, "请先填写邮箱")
        return ""
    if len(text) > 120 or not EMAIL_RE.match(text):
        raise ApiError(400, "邮箱格式不正确")
    return text


def day_cutoff(days):
    """近 N 天（含今天）的起始日期。"""
    days = to_int(days, "days", 1, 3650, default=30)
    return (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")


def query_value(ctx, key, default=None):
    value = ctx.query.get(key)
    if isinstance(value, list):
        return value[0] if value else default
    return default if value is None else value


# ==========================================================
# 健康检查 / 接口索引
# ==========================================================

@route("GET", "/api/health", auth_required=False)
def api_health(_ctx):
    return {
        "ok": True,
        "service": "健康管理系统后端",
        "version": "2.0",
        "time": db.now(),
        "storage": "sqlite",
    }


@route("GET", "/api", auth_required=False)
def api_index(_ctx):
    groups = {}
    for method, pattern, _need_auth, _handler in ROUTES:
        groups.setdefault(pattern, []).append(method)
    endpoints = [
        {"path": path, "methods": sorted(methods)}
        for path, methods in sorted(groups.items())
    ]
    return {"endpoints": endpoints, "count": len(endpoints)}


# ==========================================================
# 账号
# ==========================================================

# 注册频控：进程内滑动窗口，避免脚本批量注册（无需额外依赖）
REGISTER_WINDOW_SECONDS = 600
REGISTER_MAX_ATTEMPTS = 5
_register_hits = {}


def client_ip(headers):
    forwarded = (headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or (headers.get("X-Real-IP") or "").strip() or "unknown"


def check_register_rate(headers, account):
    ip = client_ip(headers)
    key = ip if ip != "unknown" else "account:" + str(account)
    now = time.time()
    hits = [stamp for stamp in _register_hits.get(key, [])
            if now - stamp < REGISTER_WINDOW_SECONDS]
    if len(hits) >= REGISTER_MAX_ATTEMPTS:
        raise ApiError(429, "注册过于频繁，请稍后再试", "too_many_requests")
    hits.append(now)
    _register_hits[key] = hits

    # 顺手清理过期记录，避免长期运行后字典无限增长
    if len(_register_hits) > 1000:
        for stale in list(_register_hits):
            if not [s for s in _register_hits[stale] if now - s < REGISTER_WINDOW_SECONDS]:
                _register_hits.pop(stale, None)


@route("POST", "/api/auth/register", auth_required=False)
def auth_register(ctx):
    # 保留公开注册：新注册用户只能访问自己的数据
    if auth.user_from_token(ctx.conn, ctx.token):
        raise ApiError(409, "当前已登录，无需重复注册")
    account = ctx.body.get("account")
    check_register_rate(ctx.headers, account)
    password = ctx.body.get("password")
    nickname = clean_text(ctx.body.get("nickname"), "nickname", 30, required=False)
    user = auth.register(ctx.conn, account, password, nickname)
    token = auth.create_session(ctx.conn, user["id"])
    return 201, {
        "cookie": auth.cookie_header(token),
        "user": auth.public_user(user),
    }


@route("DELETE", "/api/account")
def account_delete(ctx):
    """注销当前账号：校验密码后删除账号，业务数据随外键级联清除。"""
    auth.verify_password_or_raise(ctx.conn, ctx.user, ctx.body.get("password"))
    ctx.conn.execute("DELETE FROM users WHERE id = ?", (ctx.user_id,))
    return {"ok": True, "cookie": auth.clear_cookie_header()}


@route("POST", "/api/auth/login", auth_required=False)
def auth_login(ctx):
    user = auth.login(ctx.conn, ctx.body.get("account"), ctx.body.get("password"))
    token = auth.create_session(ctx.conn, user["id"])
    return {
        "cookie": auth.cookie_header(token),
        "user": auth.public_user(user),
    }


@route("POST", "/api/auth/logout")
def auth_logout(ctx):
    auth.logout(ctx.conn, ctx.token)
    return {"ok": True, "cookie": auth.clear_cookie_header()}


@route("GET", "/api/auth/me")
def auth_me(ctx):
    profile = ctx.conn.execute(
        "SELECT * FROM profiles WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    return {"user": auth.public_user(ctx.user), "profile": profile_json(profile)}


@route("POST", "/api/auth/password")
def auth_password(ctx):
    auth.change_password(
        ctx.conn,
        ctx.user,
        ctx.body.get("oldPassword"),
        ctx.body.get("newPassword"),
        keep_token=ctx.token,
    )
    return {"ok": True}


@route("POST", "/api/account/purge-demo")
def account_purge_demo(ctx):
    """清理误写入当前账号的「林同学」示例数据，恢复纯净空状态。"""
    conn = ctx.conn
    uid = ctx.user_id
    prof = conn.execute("SELECT nickname FROM profiles WHERE user_id = ?", (uid,)).fetchone()
    has_demo_task = conn.execute(
        "SELECT 1 FROM collab_tasks WHERE user_id = ? AND title LIKE ? LIMIT 1",
        (uid, "%本周五提醒爸爸携带 14 天家庭血压周报%"),
    ).fetchone()
    if not (prof and prof["nickname"] == "林同学（异地子女演示）") and not has_demo_task:
        return {"ok": True, "purged": False}

    for table in (
        "weight_records", "vital_records", "meal_records", "sport_records",
        "mood_records", "sleep_records", "reminders", "quick_reminders",
        "family_records", "family_members", "report_records",
        "female_status", "female_profiles", "preferences",
        "collab_tasks", "user_state", "sport_goals",
    ):
        conn.execute("DELETE FROM %s WHERE user_id = ?" % table, (uid,))
    conn.execute("DELETE FROM profiles WHERE user_id = ?", (uid,))
    conn.execute(
        "INSERT INTO profiles(user_id, nickname, updated_at) VALUES (?, ?, ?)",
        (uid, ctx.user["nickname"] or ctx.user["account"], db.now()),
    )
    return {"ok": True, "purged": True}


# ==========================================================
# 管理员数据大屏：终端日志 / 请求 / 模型调用可视化
# ==========================================================
@route("GET", "/api/admin/overview")
def admin_overview(ctx):
    auth.require_admin(ctx.user)
    return telemetry.snapshot(ctx.conn)


# ==========================================================
# 忘记密码：邮箱验证码
# ==========================================================
RESET_CODE_MINUTES = 10
RESET_CODE_COOLDOWN = 60
RESET_CODE_DAILY_LIMIT = 5
RESET_CODE_MAX_TRIES = 5


def mask_email(email):
    name, _, domain = str(email or "").partition("@")
    if not domain:
        return email or ""
    keep = name[:2] if len(name) > 2 else name[:1]
    return keep + "***@" + domain


@route("GET", "/api/auth/reset/status", auth_required=False)
def auth_reset_status(_ctx):
    return {"mailConfigured": mailer.is_configured(), "codeMinutes": RESET_CODE_MINUTES}


@route("POST", "/api/auth/forgot", auth_required=False)
def auth_forgot(ctx):
    account = clean_text(ctx.body.get("account"), "account", 40, required=True)
    if not mailer.is_configured():
        raise ApiError(503, "邮件服务还未配置，请联系管理员重置密码", "mail_not_configured")

    row = ctx.conn.execute(
        "SELECT u.id AS uid, p.email AS email FROM users u "
        "LEFT JOIN profiles p ON p.user_id = u.id WHERE u.account = ?",
        (account,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "账号不存在，请检查后重试")
    email = clean_email(row["email"])
    if not email:
        raise ApiError(400, "该账号还未绑定邮箱，请登录后在「修改基本信息」里填写")

    now = datetime.now()
    recent = ctx.conn.execute(
        "SELECT created_at FROM reset_codes WHERE user_id = ? "
        "AND created_at >= ? ORDER BY id DESC",
        (row["uid"], (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchall()
    if recent and len(recent) >= RESET_CODE_DAILY_LIMIT:
        raise ApiError(429, "今天获取验证码次数过多，请明天再试")
    if recent:
        last_time = datetime.strptime(recent[0]["created_at"], "%Y-%m-%d %H:%M:%S")
        if (now - last_time).total_seconds() < RESET_CODE_COOLDOWN:
            raise ApiError(429, "验证码已发送，请 %d 秒后再试" % RESET_CODE_COOLDOWN)

    code = "%06d" % secrets.randbelow(1000000)
    code_hash, salt = auth.hash_password(code)
    ctx.conn.execute(
        "INSERT INTO reset_codes(user_id, email, code_hash, salt, expires_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            row["uid"], email, code_hash, salt,
            (now + timedelta(minutes=RESET_CODE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S"),
            now.strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    try:
        mailer.send_code(email, code, RESET_CODE_MINUTES)
    except Exception as error:
        raise ApiError(503, "验证码邮件发送失败：%s" % error, "mail_send_failed")
    return {
        "ok": True,
        "email": mask_email(email),
        "expiresIn": RESET_CODE_MINUTES * 60,
    }


@route("POST", "/api/auth/reset", auth_required=False)
def auth_reset(ctx):
    account = clean_text(ctx.body.get("account"), "account", 40, required=True)
    code = re.sub(r"\D", "", str(ctx.body.get("code") or ""))[:6]
    if len(code) != 6:
        raise ApiError(400, "请输入 6 位数字验证码")

    row = ctx.conn.execute("SELECT * FROM users WHERE account = ?", (account,)).fetchone()
    if row is None:
        raise ApiError(404, "账号不存在，请检查后重试")

    record = ctx.conn.execute(
        "SELECT * FROM reset_codes WHERE user_id = ? ORDER BY id DESC LIMIT 1", (row["id"],)
    ).fetchone()
    if record is None:
        raise ApiError(400, "请先获取验证码")
    if record["tries"] >= RESET_CODE_MAX_TRIES:
        raise ApiError(429, "验证码错误次数过多，请重新获取")
    if datetime.now() > datetime.strptime(record["expires_at"], "%Y-%m-%d %H:%M:%S"):
        raise ApiError(400, "验证码已过期，请重新获取")

    if not auth.verify_password(code, record["code_hash"], record["salt"]):
        ctx.conn.execute(
            "UPDATE reset_codes SET tries = tries + 1 WHERE id = ?", (record["id"],)
        )
        raise ApiError(400, "验证码不正确")

    auth.reset_password(ctx.conn, row["id"], ctx.body.get("newPassword"))
    ctx.conn.execute("DELETE FROM reset_codes WHERE user_id = ?", (row["id"],))
    return {"ok": True, "message": "密码已重置，请用新密码登录"}


# ==========================================================
# 科普资讯：聚合公开 RSS（无需密钥）
# ==========================================================
NEWS_FEEDS = (
    # 中国新闻网健康频道：更新及时
    "https://www.chinanews.com.cn/rss/health.xml",
    # 人民网健康频道：作为补充
    "http://www.people.com.cn/rss/health.xml",
)
NEWS_CACHE = {}
NEWS_CACHE_SECONDS = 300
TAG_RE = re.compile(r"<[^>]+>")


def _clean_news_text(value, limit=160):
    text = TAG_RE.sub("", str(value or ""))
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _parse_feed(raw):
    try:
        root = ET.fromstring(raw)
    except Exception:
        return []
    items = []
    for node in root.iter("item"):
        title = _clean_news_text(node.findtext("title"), 80)
        link = (node.findtext("link") or "").strip()
        if not title or not link.startswith("http"):
            continue
        items.append({
            "title": title,
            "summary": _clean_news_text(node.findtext("description"), 160),
            "link": link,
            "source": _clean_news_text(node.findtext("source"), 20) or "健康资讯",
            "published": (node.findtext("pubDate") or "").strip(),
        })
    return items


def _fetch_news(query, limit):
    collected = []
    seen_links = set()
    for url in NEWS_FEEDS:
        request = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                raw = response.read()
        except Exception:
            continue
        for item in _parse_feed(raw):
            if item["link"] in seen_links:
                continue
            seen_links.add(item["link"])
            collected.append(item)
        if len(collected) >= limit * 2:
            break

    # 关键词过滤：默认「健康」时返回全部，其它词按标题/摘要匹配，匹配不到再退回全部
    if query and query != "健康":
        matched = [item for item in collected
                   if query in item["title"] or query in item["summary"]]
        if matched:
            collected = matched
    return collected[:limit]


@route("GET", "/api/news", auth_required=False)
def news_list(ctx):
    query = str(query_value(ctx, "q", "健康") or "健康").strip()[:30] or "健康"
    limit = to_int(query_value(ctx, "limit", 12), "limit", 1, 40)

    cache_key = query + "|" + str(limit)
    cached = NEWS_CACHE.get(cache_key)
    now = time.time()
    if cached and now - cached["at"] < NEWS_CACHE_SECONDS:
        return {"items": cached["items"], "source": "rss", "cached": True}

    try:
        items = _fetch_news(query, limit)
    except Exception:
        items = []

    if items:
        NEWS_CACHE[cache_key] = {"at": now, "items": items}
        return {"items": items, "source": "rss", "cached": False}
    return {"items": [], "source": "rss", "cached": False,
            "error": "资讯服务暂时不可用，请稍后再试"}


# ==========================================================
# 语音识别：阿里云一句话识别（前端上传 WAV）
# ==========================================================
@route("GET", "/api/asr/status")
def asr_status(ctx):
    return {"configured": asr.is_configured()}


@route("POST", "/api/asr")
def asr_recognize(ctx):
    if not asr.is_configured():
        raise ApiError(503, "尚未配置语音识别服务", "asr_not_configured")

    raw = str(ctx.body.get("audio") or "").strip()
    if not raw:
        raise ApiError(400, "没有收到录音内容", "empty_audio")
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[-1]
    try:
        audio = base64.b64decode(raw, validate=False)
    except Exception:
        raise ApiError(400, "录音数据格式不正确", "bad_audio")
    if len(audio) < 1600:
        raise ApiError(400, "录音太短，请按住多说几个字", "audio_too_short")

    try:
        text = asr.recognize(audio)
    except asr.AsrError as error:
        raise ApiError(502, str(error), "asr_failed")
    except Exception as error:  # noqa: BLE001 - 网络/解析等未预期异常也要给出可读原因
        import traceback

        traceback.print_exc()
        raise ApiError(502, "语音识别服务暂时不可用：%s" % str(error)[:120], "asr_failed")
    return {"text": text}


# ==========================================================
# 个人档案
# ==========================================================
PROFILE_COLUMNS = {
    "nickname": "nickname",
    "name": "name",
    "avatar": "avatar",
    "avatarImage": "avatar_image",
    "gender": "gender",
    "height": "height",
    "weight": "weight",
    "birthday": "birthday",
    "phone": "phone",
    "email": "email",
}


def profile_json(row):
    if row is None:
        return {
            "nickname": "",
            "name": "",
            "avatar": 0,
            "avatarImage": None,
            "gender": "",
            "height": 0,
            "weight": 0,
            "birthday": "",
            "phone": "",
            "email": "",
        }
    return {
        "nickname": row["nickname"] or "",
        "name": row["name"] or "",
        "avatar": row["avatar"] or 0,
        "avatarImage": row["avatar_image"],
        "gender": row["gender"] or "",
        "height": row["height"] or 0,
        "weight": row["weight"] or 0,
        "birthday": row["birthday"] or "",
        "phone": row["phone"] or "",
        "email": (row["email"] or "") if "email" in row.keys() else "",
    }


def read_profile(conn, user_id):
    return conn.execute("SELECT * FROM profiles WHERE user_id = ?", (user_id,)).fetchone()


@route("GET", "/api/profile")
def profile_get(ctx):
    return {"profile": profile_json(read_profile(ctx.conn, ctx.user_id))}


@route("PUT", "/api/profile")
def profile_update(ctx):
    values = {}

    for key in ("nickname", "name", "birthday", "phone"):
        if key in ctx.body:
            values[key] = clean_text(ctx.body[key], key, 50)

    if "email" in ctx.body:
        values["email"] = clean_email(ctx.body["email"])

    if "avatar" in ctx.body:
        values["avatar"] = to_int(ctx.body["avatar"], "avatar", 0, 99, default=0)

    if "avatarImage" in ctx.body:
        image = ctx.body["avatarImage"]
        if image in (None, ""):
            values["avatar_image"] = None
        else:
            text = str(image)
            if not text.startswith("data:image/"):
                raise ApiError(400, "头像必须是 data:image/... 的图片数据")
            if len(text) > 2_000_000:
                raise ApiError(400, "头像图片过大，请压缩后再上传")
            values["avatar_image"] = text

    if "gender" in ctx.body:
        gender = clean_text(ctx.body["gender"], "gender", 4)
        if gender and gender not in ("男", "女"):
            raise ApiError(400, "性别只能是 男 或 女")
        values["gender"] = gender

    if "height" in ctx.body:
        values["height"] = round(to_float(ctx.body["height"], "height", 0, 300, default=0), 1)

    if "weight" in ctx.body:
        values["weight"] = round(to_float(ctx.body["weight"], "weight", 0, 500, default=0), 1)

    row = read_profile(ctx.conn, ctx.user_id)
    if row is None:
        ctx.conn.execute(
            "INSERT INTO profiles(user_id, updated_at) VALUES (?, ?)", (ctx.user_id, db.now())
        )
        row = read_profile(ctx.conn, ctx.user_id)

    if values:
        pairs = [(PROFILE_COLUMNS[key], value) for key, value in values.items()]
        pairs.append(("updated_at", db.now()))
        assignments = ", ".join("%s = ?" % column for column, _value in pairs)
        ctx.conn.execute(
            "UPDATE profiles SET %s WHERE user_id = ?" % assignments,
            [value for _column, value in pairs] + [ctx.user_id],
        )

    if "nickname" in values:
        ctx.conn.execute(
            "UPDATE users SET nickname = ? WHERE id = ?", (values["nickname"], ctx.user_id)
        )

    return {"profile": profile_json(read_profile(ctx.conn, ctx.user_id))}


# ==========================================================
# 体重趋势
# ==========================================================
def weight_json(row):
    return {"id": row["id"], "date": row["date"], "weight": row["weight"]}


@route("GET", "/api/weight")
def weight_list(ctx):
    days = query_value(ctx, "days", 30)
    cutoff = day_cutoff(days)
    rows = ctx.conn.execute(
        "SELECT * FROM weight_records WHERE user_id = ? AND date >= ? ORDER BY date, id",
        (ctx.user_id, cutoff),
    ).fetchall()
    records = [weight_json(row) for row in rows]
    return {
        "records": records,
        "latest": records[-1]["weight"] if records else None,
        "days": int(days),
    }


@route("POST", "/api/weight")
def weight_create(ctx):
    weight = round(to_float(ctx.body.get("weight"), "weight", 20, 200), 1)
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    cursor = ctx.conn.execute(
        "INSERT INTO weight_records(user_id, date, weight, created_at) VALUES (?, ?, ?, ?)",
        (ctx.user_id, date, weight, db.now()),
    )
    return 201, {"record": {"id": cursor.lastrowid, "date": date, "weight": weight}}


@route("DELETE", "/api/weight/<record_id>")
def weight_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM weight_records WHERE id = ? AND user_id = ?",
        (ctx.params["record_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "记录不存在")
    return {"ok": True}


# ==========================================================
# 体征记录（体脂 / BMI / 血压 / 血糖）
# ==========================================================
VITAL_TYPES = ("fat", "bmi", "bp", "glucose")


def vital_json(row):
    return {
        "id": row["id"],
        "type": row["type"],
        "date": row["date"],
        "value": row["value"],
        "value2": row["value2"],
        "text": row["text"] or "",
    }


def latest_vitals(conn, user_id):
    bp = db.state_get(conn, user_id, "bp")
    glucose = db.state_get(conn, user_id, "glucose")
    return {"bp": bp, "glucose": glucose}


@route("GET", "/api/vitals")
def vital_list(ctx):
    vital_type = query_value(ctx, "type")
    if vital_type and vital_type not in VITAL_TYPES:
        raise ApiError(400, "type 只能是 %s 之一" % " / ".join(VITAL_TYPES))

    cutoff = day_cutoff(query_value(ctx, "days", 30))
    if vital_type:
        rows = ctx.conn.execute(
            "SELECT * FROM vital_records WHERE user_id = ? AND type = ? AND date >= ? "
            "ORDER BY date, id",
            (ctx.user_id, vital_type, cutoff),
        ).fetchall()
        return {"type": vital_type, "records": [vital_json(row) for row in rows]}

    rows = ctx.conn.execute(
        "SELECT * FROM vital_records WHERE user_id = ? AND date >= ? ORDER BY date, id",
        (ctx.user_id, cutoff),
    ).fetchall()
    grouped = {name: [] for name in VITAL_TYPES}
    for row in rows:
        grouped[row["type"]].append(vital_json(row))
    return {"records": grouped, "latest": latest_vitals(ctx.conn, ctx.user_id)}


@route("POST", "/api/vitals")
def vital_create(ctx):
    vital_type = clean_text(ctx.body.get("type"), "type", 10, required=True)
    if vital_type not in VITAL_TYPES:
        raise ApiError(400, "type 只能是 %s 之一" % " / ".join(VITAL_TYPES))

    date = clean_date(ctx.body.get("date"), "date", default=db.now()[:16])
    value = None if ctx.body.get("value") in (None, "") else to_float(ctx.body["value"], "value")
    value2 = None if ctx.body.get("value2") in (None, "") else to_float(ctx.body["value2"], "value2")

    if vital_type == "bp":
        systolic = to_float(ctx.body.get("systolic", value), "systolic", 40, 300)
        diastolic = to_float(ctx.body.get("diastolic", value2), "diastolic", 20, 200)
        if diastolic >= systolic:
            raise ApiError(400, "舒张压应小于收缩压")
        text = "%g/%g" % (systolic, diastolic)
        db.state_set(ctx.conn, ctx.user_id, "bp", {
            "systolic": systolic, "diastolic": diastolic, "date": date,
        })
        value, value2 = systolic, diastolic
    elif vital_type == "glucose":
        value = to_float(value, "value", 1, 40)
        text = "空腹血糖 %g mmol/L" % value
        db.state_set(ctx.conn, ctx.user_id, "glucose", {"value": value, "date": date})
    else:
        value = to_float(value, "value", 0, 200)
        text = clean_text(ctx.body.get("text"), "text", 100) or (
            "体脂率 %g%%" % value if vital_type == "fat" else "BMI %g" % value
        )

    cursor = ctx.conn.execute(
        "INSERT INTO vital_records(user_id, type, date, value, value2, text, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ctx.user_id, vital_type, date, value, value2, text, db.now()),
    )
    return 201, {
        "record": {"id": cursor.lastrowid, "type": vital_type, "date": date,
                   "value": value, "value2": value2, "text": text},
        "latest": latest_vitals(ctx.conn, ctx.user_id),
    }


@route("DELETE", "/api/vitals/<record_id>")
def vital_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM vital_records WHERE id = ? AND user_id = ?",
        (ctx.params["record_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "记录不存在")
    return {"ok": True}


@route("GET", "/api/vitals/latest")
def vital_latest(ctx):
    return latest_vitals(ctx.conn, ctx.user_id)


# ==========================================================
# 饮食记录
# ==========================================================
MEALS = ("早餐", "午餐", "晚餐", "加餐")


def meal_json(row):
    return {
        "id": row["id"],
        "date": row["date"],
        "meal": row["meal"],
        "text": row["text"],
        "kcal": row["kcal"],
        "protein": row["protein"],
        "carb": row["carb"],
        "fat": row["fat"],
        "fiber": row["fiber"],
        "image": row["image"] or "",
    }


@route("GET", "/api/meals")
def meal_list(ctx):
    date = query_value(ctx, "date")
    if date:
        date = clean_date(date)
        rows = ctx.conn.execute(
            "SELECT * FROM meal_records WHERE user_id = ? AND date = ? ORDER BY id",
            (ctx.user_id, date),
        ).fetchall()
    else:
        cutoff = day_cutoff(query_value(ctx, "days", 30))
        rows = ctx.conn.execute(
            "SELECT * FROM meal_records WHERE user_id = ? AND date >= ? ORDER BY date, id",
            (ctx.user_id, cutoff),
        ).fetchall()
    return {"records": [meal_json(row) for row in rows]}


@route("POST", "/api/meals")
def meal_create(ctx):
    meal = clean_text(ctx.body.get("meal"), "meal", 10, required=True)
    if meal not in MEALS:
        raise ApiError(400, "meal 只能是 %s 之一" % " / ".join(MEALS))
    text = clean_text(ctx.body.get("text"), "text", 100, required=True)
    date = clean_date(ctx.body.get("date"), "date", default=db.today())

    nutrition = ctx.body.get("nutrition")
    if not isinstance(nutrition, dict):
        nutrition = ctx.body

    values = {
        "kcal": round(to_float(nutrition.get("kcal"), "kcal", 0, 5000, default=0), 1),
        "protein": round(to_float(nutrition.get("protein"), "protein", 0, 1000, default=0), 1),
        "carb": round(to_float(nutrition.get("carb"), "carb", 0, 1000, default=0), 1),
        "fat": round(to_float(nutrition.get("fat"), "fat", 0, 1000, default=0), 1),
        "fiber": round(to_float(nutrition.get("fiber"), "fiber", 0, 500, default=0), 1),
    }

    cursor = ctx.conn.execute(
        "INSERT INTO meal_records(user_id, date, meal, text, kcal, protein, carb, fat, fiber, image, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ctx.user_id, date, meal, text, values["kcal"], values["protein"], values["carb"],
         values["fat"], values["fiber"], clean_text(ctx.body.get("image"), "image", 500), db.now()),
    )
    record = dict(values, id=cursor.lastrowid, date=date, meal=meal, text=text,
                  image=clean_text(ctx.body.get("image"), "image", 500))
    return 201, {"record": record}


@route("DELETE", "/api/meals/<record_id>")
def meal_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM meal_records WHERE id = ? AND user_id = ?",
        (ctx.params["record_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "记录不存在")
    return {"ok": True}


# ==========================================================
# 运动：目标 + 每日实际数据
# ==========================================================
def sport_json(row):
    return {
        "id": row["id"],
        "date": row["date"],
        "kcal": row["kcal"],
        "steps": row["steps"],
        "minutes": row["minutes"],
    }


def sport_goal(conn, user_id):
    row = conn.execute(
        "SELECT * FROM sport_goals WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return {"kcal": 500, "steps": 8000, "minutes": 60}
    return {"kcal": row["kcal"], "steps": row["steps"], "minutes": row["minutes"]}


@route("GET", "/api/sport")
def sport_get(ctx):
    days = to_int(query_value(ctx, "days", 7), "days", 1, 3650)
    cutoff = day_cutoff(days)
    rows = ctx.conn.execute(
        "SELECT * FROM sport_records WHERE user_id = ? AND date >= ? ORDER BY date",
        (ctx.user_id, cutoff),
    ).fetchall()
    records = [sport_json(row) for row in rows]
    return {
        "goal": sport_goal(ctx.conn, ctx.user_id),
        "records": records,
        "history": {
            item["date"]: {"kcal": item["kcal"], "steps": item["steps"], "minutes": item["minutes"]}
            for item in records
        },
        "days": days,
    }


@route("PUT", "/api/sport/goal")
def sport_goal_update(ctx):
    kcal = to_int(ctx.body.get("kcal"), "kcal", 1, 10000)
    steps = to_int(ctx.body.get("steps"), "steps", 1, 200000)
    minutes = to_int(ctx.body.get("minutes"), "minutes", 1, 1440)
    ctx.conn.execute(
        "INSERT INTO sport_goals(user_id, kcal, steps, minutes, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET kcal = excluded.kcal, steps = excluded.steps, "
        "minutes = excluded.minutes, updated_at = excluded.updated_at",
        (ctx.user_id, kcal, steps, minutes, db.now()),
    )
    return {"goal": {"kcal": kcal, "steps": steps, "minutes": minutes}}


@route("GET", "/api/sport/records")
def sport_records(ctx):
    start = query_value(ctx, "from")
    end = query_value(ctx, "to")
    sql = "SELECT * FROM sport_records WHERE user_id = ?"
    args = [ctx.user_id]
    if start:
        sql += " AND date >= ?"
        args.append(clean_date(start, "from"))
    if end:
        sql += " AND date <= ?"
        args.append(clean_date(end, "to"))
    if not start and not end:
        sql += " AND date >= ?"
        args.append(day_cutoff(query_value(ctx, "days", 7)))
    rows = ctx.conn.execute(sql + " ORDER BY date", args).fetchall()
    return {"records": [sport_json(row) for row in rows]}


@route("POST", "/api/sport/records")
def sport_record_save(ctx):
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    kcal = to_int(ctx.body.get("kcal"), "kcal", 0, 10000, default=0)
    steps = to_int(ctx.body.get("steps"), "steps", 0, 200000, default=0)
    minutes = to_int(ctx.body.get("minutes"), "minutes", 0, 1440, default=0)

    ctx.conn.execute(
        "INSERT INTO sport_records(user_id, date, kcal, steps, minutes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET kcal = excluded.kcal, steps = excluded.steps, "
        "minutes = excluded.minutes",
        (ctx.user_id, date, kcal, steps, minutes, db.now()),
    )
    row = ctx.conn.execute(
        "SELECT * FROM sport_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    ).fetchone()
    return {"record": sport_json(row)}


@route("DELETE", "/api/sport/records/<date>")
def sport_record_delete(ctx):
    date = clean_date(ctx.params["date"])
    cursor = ctx.conn.execute(
        "DELETE FROM sport_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "当天没有运动记录")
    return {"ok": True}


# ==========================================================
# 心情
# ==========================================================
MOODS = ("开心", "平静", "疲惫", "焦虑", "低落")


def mood_json(row):
    return {"date": row["date"], "mood": row["mood"], "note": row["note"] or ""}


@route("GET", "/api/mood")
def mood_list(ctx):
    days = to_int(query_value(ctx, "days", 7), "days", 1, 3650)
    cutoff = day_cutoff(days)
    rows = ctx.conn.execute(
        "SELECT * FROM mood_records WHERE user_id = ? AND date >= ? ORDER BY date",
        (ctx.user_id, cutoff),
    ).fetchall()
    records = [mood_json(row) for row in rows]
    return {
        "records": {item["date"]: {"mood": item["mood"], "note": item["note"]} for item in records},
        "list": records,
        "days": days,
    }


@route("GET", "/api/mood/<date>")
def mood_one(ctx):
    date = clean_date(ctx.params["date"])
    row = ctx.conn.execute(
        "SELECT * FROM mood_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    ).fetchone()
    return {"record": mood_json(row) if row else None}


@route("PUT", "/api/mood")
def mood_save(ctx):
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    mood = clean_text(ctx.body.get("mood"), "mood", 10, required=True)
    if mood not in MOODS:
        raise ApiError(400, "心情只能是 %s 之一" % " / ".join(MOODS))
    note = clean_text(ctx.body.get("note"), "note", 500)

    ctx.conn.execute(
        "INSERT INTO mood_records(user_id, date, mood, note, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET mood = excluded.mood, note = excluded.note",
        (ctx.user_id, date, mood, note, db.now()),
    )
    return {"record": {"date": date, "mood": mood, "note": note}}


@route("DELETE", "/api/mood/<date>")
def mood_delete(ctx):
    date = clean_date(ctx.params["date"])
    cursor = ctx.conn.execute(
        "DELETE FROM mood_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "这一天没有心情记录")
    return {"ok": True}


# ==========================================================
# 睡眠
# ==========================================================
def sleep_json(row):
    return {
        "id": row["id"],
        "date": row["date"],
        "hours": row["hours"],
        "quality": row["quality"] or "",
        "note": row["note"] or "",
    }


@route("GET", "/api/sleep")
def sleep_list(ctx):
    cutoff = day_cutoff(query_value(ctx, "days", 30))
    rows = ctx.conn.execute(
        "SELECT * FROM sleep_records WHERE user_id = ? AND date >= ? ORDER BY date",
        (ctx.user_id, cutoff),
    ).fetchall()
    return {"records": [sleep_json(row) for row in rows]}


@route("POST", "/api/sleep")
def sleep_save(ctx):
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    hours = round(to_float(ctx.body.get("hours"), "hours", 0, 24, default=0), 1)
    quality = clean_text(ctx.body.get("quality"), "quality", 20)
    note = clean_text(ctx.body.get("note"), "note", 200)

    ctx.conn.execute(
        "INSERT INTO sleep_records(user_id, date, hours, quality, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET hours = excluded.hours, "
        "quality = excluded.quality, note = excluded.note",
        (ctx.user_id, date, hours, quality, note, db.now()),
    )
    row = ctx.conn.execute(
        "SELECT * FROM sleep_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    ).fetchone()
    return {"record": sleep_json(row)}


@route("DELETE", "/api/sleep/<date>")
def sleep_delete(ctx):
    date = clean_date(ctx.params["date"])
    cursor = ctx.conn.execute(
        "DELETE FROM sleep_records WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "这一天没有睡眠记录")
    return {"ok": True}


# ==========================================================
# 综合设置：活动水平、最新血压与血糖
# ==========================================================
ACTIVITY_LEVELS = (1.2, 1.375, 1.55, 1.725)


def settings_json(ctx):
    return {
        "dietActivity": db.state_get(ctx.conn, ctx.user_id, "dietActivity", 1.375),
        "bp": db.state_get(ctx.conn, ctx.user_id, "bp"),
        "glucose": db.state_get(ctx.conn, ctx.user_id, "glucose"),
        "activityLevels": list(ACTIVITY_LEVELS),
    }


@route("GET", "/api/settings")
def settings_get(ctx):
    return settings_json(ctx)


@route("PUT", "/api/settings")
def settings_update(ctx):
    if "dietActivity" in ctx.body or "activity" in ctx.body:
        raw = ctx.body.get("dietActivity", ctx.body.get("activity"))
        activity = round(to_float(raw, "dietActivity", 0.9, 2.5), 3)
        db.state_set(ctx.conn, ctx.user_id, "dietActivity", activity)

    if "bp" in ctx.body:
        bp = ctx.body.get("bp")
        if bp in (None, ""):
            db.state_delete(ctx.conn, ctx.user_id, "bp")
        elif isinstance(bp, dict):
            systolic = to_float(bp.get("systolic"), "systolic", 40, 300)
            diastolic = to_float(bp.get("diastolic"), "diastolic", 20, 200)
            if diastolic >= systolic:
                raise ApiError(400, "舒张压应小于收缩压")
            db.state_set(ctx.conn, ctx.user_id, "bp", {
                "systolic": systolic, "diastolic": diastolic, "date": db.now()[:16],
            })
        else:
            raise ApiError(400, "bp 需要是包含 systolic / diastolic 的对象")

    if "glucose" in ctx.body:
        glucose = ctx.body.get("glucose")
        if glucose in (None, ""):
            db.state_delete(ctx.conn, ctx.user_id, "glucose")
        else:
            value = to_float(glucose, "glucose", 1, 40)
            db.state_set(ctx.conn, ctx.user_id, "glucose", {"value": value, "date": db.now()[:16]})

    return settings_json(ctx)


# ==========================================================
# 关怀提醒
# ==========================================================
def reminder_json(row):
    return {
        "id": row["id"],
        "memberId": row["member_id"],
        "title": row["title"],
        "date": row["date"],
        "done": bool(row["done"]),
    }


@route("GET", "/api/reminders")
def reminder_list(ctx):
    member_id = query_value(ctx, "memberId")
    pending = query_value(ctx, "pending")

    sql = "SELECT * FROM reminders WHERE user_id = ?"
    args = [ctx.user_id]
    if member_id:
        sql += " AND member_id = ?"
        args.append(member_id)
    if pending not in (None, "", "0"):
        sql += " AND done = 0"
    rows = ctx.conn.execute(sql + " ORDER BY date, created_at", args).fetchall()
    return {"reminders": [reminder_json(row) for row in rows]}


def ensure_member(conn, user_id, member_id):
    if not member_id:
        return
    row = conn.execute(
        "SELECT id FROM family_members WHERE id = ? AND user_id = ?", (member_id, user_id)
    ).fetchone()
    if row is None:
        raise ApiError(400, "指定的家人不存在")


@route("POST", "/api/reminders")
def reminder_create(ctx):
    title = clean_text(ctx.body.get("title"), "title", 60, required=True)
    member_id = clean_text(ctx.body.get("memberId"), "memberId", 20) or None
    ensure_member(ctx.conn, ctx.user_id, member_id)

    raw_dates = ctx.body.get("dates")
    if isinstance(raw_dates, list) and raw_dates:
        dates = [clean_date(item, "dates") for item in raw_dates][:30]
    else:
        dates = [clean_date(ctx.body.get("date"), "date", default=db.today())]

    created = []
    for date in dict.fromkeys(dates):
        reminder_id = "r" + db.new_id()
        ctx.conn.execute(
            "INSERT INTO reminders(id, user_id, member_id, title, date, done, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (reminder_id, ctx.user_id, member_id, title, date, db.now(), db.now()),
        )
        created.append({"id": reminder_id, "memberId": member_id, "title": title,
                        "date": date, "done": False})
    return 201, {"reminders": created}


@route("PATCH", "/api/reminders/<reminder_id>")
def reminder_update(ctx):
    row = ctx.conn.execute(
        "SELECT * FROM reminders WHERE id = ? AND user_id = ?",
        (ctx.params["reminder_id"], ctx.user_id),
    ).fetchone()
    if row is None:
        raise ApiError(404, "提醒不存在")

    updates = {}
    if "title" in ctx.body:
        updates["title"] = clean_text(ctx.body["title"], "title", 60, required=True)
    if "date" in ctx.body:
        updates["date"] = clean_date(ctx.body["date"], "date")
    if "done" in ctx.body:
        updates["done"] = 1 if to_bool(ctx.body["done"]) else 0
    if "memberId" in ctx.body:
        member_id = clean_text(ctx.body["memberId"], "memberId", 20) or None
        ensure_member(ctx.conn, ctx.user_id, member_id)
        updates["member_id"] = member_id

    if updates:
        updates["updated_at"] = db.now()
        assignments = ", ".join("%s = ?" % key for key in updates)
        ctx.conn.execute(
            "UPDATE reminders SET %s WHERE id = ? AND user_id = ?" % assignments,
            list(updates.values()) + [ctx.params["reminder_id"], ctx.user_id],
        )

    row = ctx.conn.execute(
        "SELECT * FROM reminders WHERE id = ? AND user_id = ?",
        (ctx.params["reminder_id"], ctx.user_id),
    ).fetchone()
    return {"reminder": reminder_json(row)}


@route("DELETE", "/api/reminders/<reminder_id>")
def reminder_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM reminders WHERE id = ? AND user_id = ?",
        (ctx.params["reminder_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "提醒不存在")
    return {"ok": True}


@route("DELETE", "/api/reminders")
def reminder_clear(ctx):
    if query_value(ctx, "done") in ("1", "true"):
        cursor = ctx.conn.execute(
            "DELETE FROM reminders WHERE user_id = ? AND done = 1", (ctx.user_id,)
        )
    else:
        cursor = ctx.conn.execute(
            "DELETE FROM reminders WHERE user_id = ?", (ctx.user_id,)
        )
    return {"ok": True, "removed": cursor.rowcount}


# ==========================================================
# 常用提醒
# ==========================================================
def quick_json(row):
    return {"id": row["id"], "label": row["label"], "text": row["text"]}


@route("GET", "/api/quick-reminders")
def quick_list(ctx):
    rows = ctx.conn.execute(
        "SELECT * FROM quick_reminders WHERE user_id = ? ORDER BY sort, created_at",
        (ctx.user_id,),
    ).fetchall()
    return {"reminders": [quick_json(row) for row in rows]}


@route("POST", "/api/quick-reminders")
def quick_create(ctx):
    label = clean_text(ctx.body.get("label"), "label", 30, required=True)
    text = clean_text(ctx.body.get("text"), "text", 100) or label

    exists = ctx.conn.execute(
        "SELECT id FROM quick_reminders WHERE user_id = ? AND (text = ? OR label = ?)",
        (ctx.user_id, text, label),
    ).fetchone()
    if exists:
        raise ApiError(409, "这条常用提醒已存在", "conflict")

    reminder_id = "q" + db.new_id()
    sort = ctx.conn.execute(
        "SELECT COALESCE(MAX(sort), -1) + 1 AS next FROM quick_reminders WHERE user_id = ?",
        (ctx.user_id,),
    ).fetchone()["next"]
    ctx.conn.execute(
        "INSERT INTO quick_reminders(id, user_id, label, text, sort, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (reminder_id, ctx.user_id, label, text, sort, db.now()),
    )
    return 201, {"reminder": {"id": reminder_id, "label": label, "text": text}}


@route("DELETE", "/api/quick-reminders/<reminder_id>")
def quick_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM quick_reminders WHERE id = ? AND user_id = ?",
        (ctx.params["reminder_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "常用提醒不存在")
    return {"ok": True}


# ==========================================================
# 家人健康：成员与健康记录
# ==========================================================
MEMBER_FIELDS = {
    "relation": ("relation", 20),
    "name": ("name", 30),
    "conditions": ("conditions", 200),
    "medications": ("medications", 200),
    "emergencyName": ("emergency_name", 50),
    "emergencyPhone": ("emergency_phone", 30),
}


def member_json(row):
    return {
        "id": row["id"],
        "relation": row["relation"],
        "name": row["name"] or "",
        "age": row["age"] or 0,
        "conditions": row["conditions"] or "",
        "medications": row["medications"] or "",
        "emergencyName": row["emergency_name"] or "",
        "emergencyPhone": row["emergency_phone"] or "",
    }


@route("GET", "/api/family/members")
def family_members(ctx):
    rows = ctx.conn.execute(
        "SELECT * FROM family_members WHERE user_id = ? ORDER BY created_at, id", (ctx.user_id,)
    ).fetchall()
    return {"members": [member_json(row) for row in rows]}


@route("POST", "/api/family/members")
def family_member_create(ctx):
    relation = clean_text(ctx.body.get("relation"), "relation", 20, required=True)
    member_id = "m" + db.new_id()
    age = to_int(ctx.body.get("age"), "age", 0, 150, default=0)

    values = {}
    for key, (column, limit) in MEMBER_FIELDS.items():
        if key != "relation":
            values[column] = clean_text(ctx.body.get(key), key, limit)

    ctx.conn.execute(
        "INSERT INTO family_members(id, user_id, relation, name, age, conditions, medications, "
        "emergency_name, emergency_phone, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (member_id, ctx.user_id, relation, values["name"], age, values["conditions"],
         values["medications"], values["emergency_name"], values["emergency_phone"],
         db.now(), db.now()),
    )
    row = ctx.conn.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)
    ).fetchone()
    return 201, {"member": member_json(row)}


@route("PUT", "/api/family/members/<member_id>")
def family_member_update(ctx):
    row = ctx.conn.execute(
        "SELECT * FROM family_members WHERE id = ? AND user_id = ?",
        (ctx.params["member_id"], ctx.user_id),
    ).fetchone()
    if row is None:
        raise ApiError(404, "家人档案不存在")

    updates = {}
    for key, (column, limit) in MEMBER_FIELDS.items():
        if key in ctx.body:
            updates[column] = clean_text(ctx.body[key], key, limit)
    if "age" in ctx.body:
        updates["age"] = to_int(ctx.body["age"], "age", 0, 150, default=0)

    if updates:
        updates["updated_at"] = db.now()
        assignments = ", ".join("%s = ?" % key for key in updates)
        ctx.conn.execute(
            "UPDATE family_members SET %s WHERE id = ? AND user_id = ?" % assignments,
            list(updates.values()) + [ctx.params["member_id"], ctx.user_id],
        )

    row = ctx.conn.execute(
        "SELECT * FROM family_members WHERE id = ? AND user_id = ?",
        (ctx.params["member_id"], ctx.user_id),
    ).fetchone()
    return {"member": member_json(row)}


@route("DELETE", "/api/family/members/<member_id>")
def family_member_delete(ctx):
    member_id = ctx.params["member_id"]
    row = ctx.conn.execute(
        "SELECT id FROM family_members WHERE id = ? AND user_id = ?", (member_id, ctx.user_id)
    ).fetchone()
    if row is None:
        raise ApiError(404, "家人档案不存在")

    ctx.conn.execute("DELETE FROM family_records WHERE user_id = ? AND member_id = ?",
                     (ctx.user_id, member_id))
    ctx.conn.execute("DELETE FROM reminders WHERE user_id = ? AND member_id = ?",
                     (ctx.user_id, member_id))
    ctx.conn.execute("DELETE FROM family_members WHERE id = ? AND user_id = ?",
                     (member_id, ctx.user_id))
    return {"ok": True}


def family_record_json(row):
    return {
        "id": row["id"],
        "memberId": row["member_id"],
        "type": row["type"],
        "date": row["date"],
        "content": row["content"] or "",
    }


@route("GET", "/api/family/records")
def family_records(ctx):
    member_id = query_value(ctx, "memberId")
    sql = "SELECT * FROM family_records WHERE user_id = ?"
    args = [ctx.user_id]
    if member_id:
        sql += " AND member_id = ?"
        args.append(member_id)
    rows = ctx.conn.execute(sql + " ORDER BY date DESC, created_at DESC", args).fetchall()
    return {"records": [family_record_json(row) for row in rows]}


@route("POST", "/api/family/records")
def family_record_create(ctx):
    member_id = clean_text(ctx.body.get("memberId"), "memberId", 20, required=True)
    ensure_member(ctx.conn, ctx.user_id, member_id)

    record_type = clean_text(ctx.body.get("type"), "type", 20, required=True)
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    content = clean_text(ctx.body.get("content"), "content", 200)

    record_id = "f" + db.new_id()
    ctx.conn.execute(
        "INSERT INTO family_records(id, user_id, member_id, type, date, content, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (record_id, ctx.user_id, member_id, record_type, date, content, db.now()),
    )
    return 201, {
        "record": {"id": record_id, "memberId": member_id, "type": record_type,
                   "date": date, "content": content}
    }


@route("DELETE", "/api/family/records/<record_id>")
def family_record_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM family_records WHERE id = ? AND user_id = ?",
        (ctx.params["record_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "健康记录不存在")
    return {"ok": True}


# ==========================================================
# 文件上传：头像、餐食图片等
# ==========================================================
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
DATA_URL_RE = re.compile(r"^data:([\w.+-]+/[\w.+-]+);base64,(.+)$", re.S)
MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def save_upload(conn, user_id, original_name, mime, data):
    ext = MIME_EXT.get(mime) or os.path.splitext(original_name or "")[1][:10] or ".bin"
    filename = db.new_id() + ext
    os.makedirs(db.UPLOAD_DIR, exist_ok=True)
    with open(os.path.join(db.UPLOAD_DIR, filename), "wb") as handle:
        handle.write(data)

    file_id = "u" + db.new_id()
    conn.execute(
        "INSERT INTO uploads(id, user_id, filename, original_name, mime, size, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (file_id, user_id, filename, original_name or filename, mime, len(data), db.now()),
    )
    return {
        "id": file_id,
        "name": original_name or filename,
        "url": "/uploads/" + filename,
        "mime": mime,
        "size": len(data),
    }


@route("POST", "/api/uploads")
def upload_create(ctx):
    from urllib.parse import unquote

    content_type = (ctx.headers.get("Content-Type") or "").split(";")[0].strip().lower()

    if content_type == "application/json":
        name = unquote(ctx.headers.get("X-File-Name") or "") or ctx.body.get("name") or "upload"
        data_url = ctx.body.get("dataUrl") or ctx.body.get("data")
        matched = DATA_URL_RE.match(str(data_url or ""))
        if not matched:
            raise ApiError(400, "dataUrl 需要是 data:<mime>;base64,<数据> 格式")
        mime = matched.group(1)
        try:
            data = base64.b64decode(matched.group(2), validate=True)
        except (ValueError, TypeError):
            raise ApiError(400, "图片数据无法解析")
    else:
        name = unquote(ctx.headers.get("X-File-Name") or "") or "upload"
        mime = content_type or "application/octet-stream"
        data = ctx.raw_body

    if not data:
        raise ApiError(400, "没有收到文件内容")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ApiError(413, "文件超过 12MB，请压缩后再上传")

    return 201, {"file": save_upload(ctx.conn, ctx.user_id, name, mime, data)}


@route("GET", "/api/uploads")
def upload_list(ctx):
    rows = ctx.conn.execute(
        "SELECT * FROM uploads WHERE user_id = ? ORDER BY created_at DESC", (ctx.user_id,)
    ).fetchall()
    return {
        "files": [
            {"id": row["id"], "name": row["original_name"], "url": "/uploads/" + row["filename"],
             "mime": row["mime"], "size": row["size"], "createdAt": row["created_at"]}
            for row in rows
        ]
    }


@route("DELETE", "/api/uploads/<file_id>")
def upload_delete(ctx):
    row = ctx.conn.execute(
        "SELECT * FROM uploads WHERE id = ? AND user_id = ?", (ctx.params["file_id"], ctx.user_id)
    ).fetchone()
    if row is None:
        raise ApiError(404, "文件不存在")

    path = os.path.join(db.UPLOAD_DIR, row["filename"])
    if os.path.isfile(path):
        os.remove(path)
    ctx.conn.execute("DELETE FROM uploads WHERE id = ? AND user_id = ?",
                     (ctx.params["file_id"], ctx.user_id))
    return {"ok": True}


# ==========================================================
# AI 健康助手：调用 backend/ai.py（OpenAI 兼容接口）
# ==========================================================
AI_PLACEHOLDER_REPLY = (
    "AI 健康助手接口已经就绪，但目前还没有配置大模型密钥。"
    "配置后，这里会根据你的体重、饮食、运动与睡眠数据给出个性化建议。"
)


def health_summary(conn, uid):
    """拼给模型的健康数据摘要：只放数值，不含账号、手机号等身份信息。"""
    parts = []

    profile = read_profile(conn, uid)
    if profile:
        bits = []
        if profile["gender"]:
            bits.append(profile["gender"])
        if profile["height"]:
            bits.append("身高 %.0fcm" % profile["height"])
        if profile["weight"]:
            bits.append("体重 %.1fkg" % profile["weight"])
        if bits:
            parts.append("基本信息：" + "、".join(bits))

    rows = conn.execute(
        "SELECT date, weight FROM weight_records WHERE user_id = ? ORDER BY date DESC LIMIT 5",
        (uid,),
    ).fetchall()
    if rows:
        trend = "、".join("%s %.1fkg" % (row["date"][5:10], row["weight"])
                         for row in reversed(rows))
        parts.append("最近体重记录：" + trend)

    since = day_cutoff(7)
    total, count = conn.execute(
        "SELECT COALESCE(SUM(kcal), 0), COUNT(*) FROM meal_records "
        "WHERE user_id = ? AND date >= ?", (uid, since),
    ).fetchone()
    if count:
        parts.append("近 7 天饮食：%d 餐，合计约 %d kcal，日均约 %d kcal"
                     % (count, total, total / 7))

    kcal, steps, minutes = conn.execute(
        "SELECT COALESCE(SUM(kcal), 0), COALESCE(SUM(steps), 0), COALESCE(SUM(minutes), 0) "
        "FROM sport_records WHERE user_id = ? AND date >= ?", (uid, since),
    ).fetchone()
    if kcal or steps or minutes:
        parts.append("近 7 天运动：消耗约 %d kcal，%d 步，%d 分钟" % (kcal, steps, minutes))

    rows = conn.execute(
        "SELECT date, hours, quality FROM sleep_records WHERE user_id = ? "
        "ORDER BY date DESC LIMIT 3", (uid,),
    ).fetchall()
    if rows:
        items = ["%s %.1f 小时%s" % (row["date"][5:10], row["hours"] or 0,
                                     ("（%s）" % row["quality"]) if row["quality"] else "")
                 for row in rows]
        parts.append("最近睡眠：" + "、".join(items))

    row = conn.execute(
        "SELECT date, mood, note FROM mood_records WHERE user_id = ? ORDER BY date DESC LIMIT 1",
        (uid,),
    ).fetchone()
    if row:
        parts.append("最近心情：%s %s%s" % (row["date"][5:10], row["mood"] or "",
                                          ("（%s）" % row["note"]) if row["note"] else ""))

    bp_rows = conn.execute(
        "SELECT date, text FROM vital_records WHERE user_id = ? AND type = 'bp' ORDER BY date DESC LIMIT 5",
        (uid,),
    ).fetchall()
    if bp_rows:
        bp_text = "、".join("%s %s" % (str(r["date"])[5:10], r["text"] or "") for r in reversed(bp_rows))
        parts.append("本人最近血压：" + bp_text)

    fam_members = conn.execute(
        "SELECT id, relation, name, age, conditions, medications FROM family_members WHERE user_id = ?",
        (uid,),
    ).fetchall()
    if fam_members:
        m_items = []
        for m in fam_members[:4]:
            desc = m["relation"] or m["name"] or "家人"
            if m["age"]:
                desc += "(%s岁)" % m["age"]
            if m["conditions"]:
                desc += " 慢病:%s" % m["conditions"]
            if m["medications"]:
                desc += " 用药:%s" % m["medications"]
            m_items.append(desc)
        parts.append("家庭成员慢病档案：" + "；".join(m_items))

    fam_rec = conn.execute(
        "SELECT r.date, r.type, r.content, m.relation FROM family_records r "
        "LEFT JOIN family_members m ON r.member_id = m.id AND r.user_id = m.user_id "
        "WHERE r.user_id = ? ORDER BY r.date DESC, r.created_at DESC LIMIT 5",
        (uid,),
    ).fetchall()
    if fam_rec:
        fr_items = ["%s %s(%s):%s" % (str(r["date"])[5:10], r["relation"] or "家人", r["type"], r["content"] or "")
                    for r in reversed(fam_rec)]
        parts.append("家庭成员近期慢病记录：" + "；".join(fr_items))

    return "\n".join(parts) if parts else "暂无健康记录。"


def ai_message_json(row):
    return {"id": row["id"], "role": row["role"], "content": row["content"],
            "createdAt": row["created_at"]}


def conversation_title(text):
    text = " ".join((text or "").split())
    if not text:
        return "新对话"
    return text[:24] + ("…" if len(text) > 24 else "")


def conversation_json(row):
    return {"id": row["id"], "title": row["title"],
            "updatedAt": row["updated_at"], "count": row["cnt"]}


def latest_conversation(conn, user_id):
    return conn.execute(
        "SELECT id, title FROM ai_conversations WHERE user_id = ? "
        "ORDER BY updated_at DESC, id DESC LIMIT 1", (user_id,),
    ).fetchone()


@route("GET", "/api/ai/conversations")
def ai_conversation_list(ctx):
    rows = ctx.conn.execute(
        "SELECT c.id, c.title, c.updated_at, "
        "(SELECT COUNT(*) FROM ai_messages m WHERE m.conversation_id = c.id) AS cnt "
        "FROM ai_conversations c WHERE c.user_id = ? "
        "ORDER BY c.updated_at DESC, c.id DESC LIMIT 50",
        (ctx.user_id,),
    ).fetchall()
    return {"conversations": [conversation_json(row) for row in rows]}


@route("GET", "/api/ai/conversations/<cid>")
def ai_conversation_detail(ctx):
    cid = to_int(ctx.params.get("cid"), "id", 1, 10 ** 9)
    row = ctx.conn.execute(
        "SELECT id, title FROM ai_conversations WHERE id = ? AND user_id = ?",
        (cid, ctx.user_id),
    ).fetchone()
    if row is None:
        raise ApiError(404, "对话不存在", "not_found")
    rows = ctx.conn.execute(
        "SELECT * FROM ai_messages WHERE conversation_id = ? AND user_id = ? ORDER BY id",
        (cid, ctx.user_id),
    ).fetchall()
    return {"id": row["id"], "title": row["title"],
            "messages": [ai_message_json(item) for item in rows]}


@route("DELETE", "/api/ai/conversations/<cid>")
def ai_conversation_delete(ctx):
    cid = to_int(ctx.params.get("cid"), "id", 1, 10 ** 9)
    row = ctx.conn.execute(
        "SELECT id FROM ai_conversations WHERE id = ? AND user_id = ?",
        (cid, ctx.user_id),
    ).fetchone()
    if row is None:
        raise ApiError(404, "对话不存在", "not_found")
    ctx.conn.execute("DELETE FROM ai_messages WHERE conversation_id = ? AND user_id = ?",
                     (cid, ctx.user_id))
    ctx.conn.execute("DELETE FROM ai_conversations WHERE id = ? AND user_id = ?",
                     (cid, ctx.user_id))
    return {"ok": True, "id": cid}


@route("GET", "/api/ai/history")
def ai_history(ctx):
    """取最近一条对话，供悬浮窗与整页继续聊。"""
    limit = to_int(query_value(ctx, "limit", 50), "limit", 1, 200)
    row = latest_conversation(ctx.conn, ctx.user_id)
    if row is None:
        return {"messages": [], "conversationId": None, "title": "",
                "configured": ai.is_configured()}
    rows = ctx.conn.execute(
        "SELECT * FROM ai_messages WHERE conversation_id = ? AND user_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (row["id"], ctx.user_id, limit),
    ).fetchall()
    return {"messages": [ai_message_json(item) for item in reversed(rows)],
            "conversationId": row["id"], "title": row["title"],
            "configured": ai.is_configured()}


@route("POST", "/api/ai/chat")
def ai_chat(ctx):
    message = clean_text(ctx.body.get("message"), "message", 2000, required=True)

    cid = ctx.body.get("conversationId")
    if cid in (None, "", 0):
        cid = None
    else:
        cid = to_int(cid, "conversationId", 1, 10 ** 9)
        row = ctx.conn.execute(
            "SELECT id FROM ai_conversations WHERE id = ? AND user_id = ?",
            (cid, ctx.user_id),
        ).fetchone()
        if row is None:
            cid = None

    if cid is None:
        now = db.now()
        cursor = ctx.conn.execute(
            "INSERT INTO ai_conversations(user_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (ctx.user_id, conversation_title(message), now, now),
        )
        cid = cursor.lastrowid

    rows = ctx.conn.execute(
        "SELECT role, content FROM ai_messages WHERE conversation_id = ? AND user_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (cid, ctx.user_id, ai.MAX_HISTORY),
    ).fetchall()
    history = [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]

    summary = health_summary(ctx.conn, ctx.user_id)
    record_refs = guidelines.collect_record_refs(ctx.conn, ctx.user_id)
    matched_guidelines = guidelines.retrieve_guidelines(message, summary, top_k=3)

    reply, meta = ai.generate_reply(
        message,
        history=history,
        context=summary,
        guideline_items=matched_guidelines,
        record_refs=record_refs,
    )

    # 识别「测了血压 148/92」「开始跑步」「吃了…帮我记到晚餐」等受限动作
    action = ai.detect_action(message)
    if action and action.get("type") == "bp_record":
        recent_bp = _recent_bp_for_member(ctx.conn, ctx.user_id, action.get("member"))
        action["validation"] = validator.validate_bp(
            action.get("systolic"),
            action.get("diastolic"),
            pulse=action.get("pulse"),
            recent_readings=recent_bp,
        )
    elif action and action.get("type") == "meal_add":
        try:
            data, _meta = ai.estimate_food(action.get("text") or message)
        except ai.AiError:
            data = {}
        clamped = validator.clamp_meal_items(data.get("foods") or [], max_items=8)
        if clamped["foods"]:
            action["foods"] = clamped["foods"]
            action["total"] = clamped["total"]
            action["clampedCount"] = clamped["clampedCount"]
            action["droppedCount"] = clamped["droppedCount"]

    now = db.now()
    ctx.conn.execute(
        "INSERT INTO ai_messages(user_id, conversation_id, role, content, created_at) "
        "VALUES (?, ?, 'user', ?, ?)",
        (ctx.user_id, cid, message, now),
    )
    ctx.conn.execute(
        "INSERT INTO ai_messages(user_id, conversation_id, role, content, created_at) "
        "VALUES (?, ?, 'assistant', ?, ?)",
        (ctx.user_id, cid, reply, now),
    )
    ctx.conn.execute(
        "UPDATE ai_conversations SET updated_at = ? WHERE id = ? AND user_id = ?",
        (now, cid, ctx.user_id),
    )
    return {
        "reply": reply,
        "conversationId": cid,
        "action": action,
        "citations": {
            "records": record_refs[:4],
            "guidelines": [
                {"id": g["id"], "source": g["source"], "title": g["title"], "summary": g["summary"]}
                for g in matched_guidelines
            ],
            "safetyNotice": "本建议仅用于家庭健康监测与科普参考，不构成医疗诊断。",
        },
        "configured": meta["configured"],
        "degraded": meta["degraded"],
        "provider": meta["provider"],
        "model": meta["model"],
        "error": meta["error"],
    }


@route("DELETE", "/api/ai/history")
def ai_clear(ctx):
    cursor = ctx.conn.execute("DELETE FROM ai_messages WHERE user_id = ?", (ctx.user_id,))
    return {"ok": True, "removed": cursor.rowcount}


# ==========================================================
# 图片识别（餐食 / 体检报告）
# ==========================================================
VISION_DAILY_LIMIT = 20          # 每用户每天最多识别次数，防止额度被刷


def _vision_count(conn, uid):
    """识别次数按“用户 + 日期”存在数据库，重启服务不清零。"""
    state = db.state_get(conn, uid, "visionUsage", {})
    if not isinstance(state, dict):
        return 0
    try:
        return int(state.get(datetime.now().strftime("%Y-%m-%d"), 0))
    except (TypeError, ValueError):
        return 0


def _vision_bump(conn, uid):
    today = datetime.now().strftime("%Y-%m-%d")
    # 只保留当天计数，避免这张状态表无限增长
    db.state_set(conn, uid, "visionUsage", {today: _vision_count(conn, uid) + 1})


def _bounded_float(value, minimum, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < minimum or number > maximum:
        return None
    return round(number, 1)


def _short_text(value, limit):
    return str(value or "").strip()[:limit]


def normalize_meal_result(raw):
    foods = []
    for item in (raw.get("foods") or [])[:12]:
        if not isinstance(item, dict):
            continue
        name = _short_text(item.get("name"), 30)
        if not name:
            continue
        foods.append({
            "name": name,
            "portion": _short_text(item.get("portion"), 24),
            "kcal": _bounded_float(item.get("kcal"), 0, 1500) or 0,
        })

    total = raw.get("total") if isinstance(raw.get("total"), dict) else {}
    return {
        "foods": foods,
        "total": {
            "kcal": _bounded_float(total.get("kcal"), 0, 5000) or 0,
            "protein": _bounded_float(total.get("protein"), 0, 500) or 0,
            "carb": _bounded_float(total.get("carb"), 0, 500) or 0,
            "fat": _bounded_float(total.get("fat"), 0, 500) or 0,
            "fiber": _bounded_float(total.get("fiber"), 0, 200) or 0,
        },
        "note": _short_text(raw.get("note"), 120),
    }


def normalize_report_result(raw):
    items = []
    for item in (raw.get("items") or [])[:60]:
        if not isinstance(item, dict):
            continue
        name = _short_text(item.get("name"), 30)
        if not name:
            continue
        items.append({
            "name": name,
            "value": _short_text(item.get("value"), 20),
            "unit": _short_text(item.get("unit"), 12),
            "ref": _short_text(item.get("ref"), 30),
            "abnormal": bool(item.get("abnormal")),
        })

    abnormal = [_short_text(text, 80) for text in (raw.get("abnormal") or [])[:20]]
    date = _short_text(raw.get("date"), 10)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        date = ""

    return {
        "date": date,
        "weight": _bounded_float(raw.get("weight"), 0, 500),
        "fat": _bounded_float(raw.get("fat"), 0, 80),
        "bmi": _bounded_float(raw.get("bmi"), 0, 100),
        "systolic": _bounded_float(raw.get("systolic"), 40, 300),
        "diastolic": _bounded_float(raw.get("diastolic"), 20, 200),
        "glucose": _bounded_float(raw.get("glucose"), 0, 40),
        "items": items,
        "abnormal": [text for text in abnormal if text],
    }


def _recent_bp_for_member(conn, uid, member_hint=None):
    """提取本人或指定家庭成员近 7 条血压记录，用于历史基线一致性校验。"""
    readings = []
    if member_hint and member_hint != "本人":
        rows = conn.execute(
            "SELECT r.content FROM family_records r "
            "LEFT JOIN family_members m ON r.member_id = m.id AND r.user_id = m.user_id "
            "WHERE r.user_id = ? AND (m.relation = ? OR m.name = ? OR m.id = ?) "
            "ORDER BY r.date DESC, r.created_at DESC LIMIT 10",
            (uid, member_hint, member_hint, member_hint),
        ).fetchall()
        for row in rows:
            readings.append({"content": row["content"] or ""})
    if not readings:
        rows = conn.execute(
            "SELECT value, value2, text FROM vital_records "
            "WHERE user_id = ? AND type = 'bp' ORDER BY date DESC, id DESC LIMIT 10",
            (uid,),
        ).fetchall()
        for row in rows:
            readings.append({"systolic": row["value"], "diastolic": row["value2"], "text": row["text"]})
    return list(reversed(readings))


def normalize_bp_meter_result(raw):
    raw = raw if isinstance(raw, dict) else {}
    return {
        "systolic": _bounded_float(raw.get("systolic"), 40, 300),
        "diastolic": _bounded_float(raw.get("diastolic"), 20, 200),
        "pulse": _bounded_float(raw.get("pulse"), 30, 220),
        "measuredPeriod": _short_text(raw.get("measuredPeriod"), 12) or "未知",
        "imageQuality": _short_text(raw.get("imageQuality"), 24) or "清晰",
        "confidence": _bounded_float(raw.get("confidence"), 0, 1),
        "note": _short_text(raw.get("note"), 120),
    }


@route("POST", "/api/ai/vision")
def ai_vision(ctx):
    task = clean_text(ctx.body.get("task"), "task", 12, required=True)
    if task not in ("meal", "report", "bp_meter"):
        raise ApiError(400, "task 只能是 meal、report 或 bp_meter")

    image_url = clean_text(ctx.body.get("imageUrl"), "imageUrl", 200, required=True)
    filename = os.path.basename(image_url) if image_url.startswith("/uploads/") else ""
    if not filename:
        raise ApiError(400, "imageUrl 必须是本站上传的图片地址")

    row = ctx.conn.execute(
        "SELECT * FROM uploads WHERE filename = ? AND user_id = ?", (filename, ctx.user_id)
    ).fetchone()
    if row is None:
        raise ApiError(404, "图片不存在或无权访问")

    path = os.path.join(db.UPLOAD_DIR, filename)
    if not os.path.isfile(path):
        raise ApiError(404, "图片文件已丢失，请重新上传")
    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        raise ApiError(413, "图片超过 12MB，请压缩后再试")

    if not ai.is_configured():
        raise ApiError(503, "尚未配置图像识别模型，请先在 ai_local.env 填入密钥", "ai_not_configured")

    used = _vision_count(ctx.conn, ctx.user_id)
    if used >= VISION_DAILY_LIMIT:
        raise ApiError(429, "今天的图片识别次数已用完（每天 %d 次）" % VISION_DAILY_LIMIT,
                       "vision_quota")

    with open(path, "rb") as handle:
        data = handle.read()

    try:
        raw, meta = ai.vision(data, row["mime"], task)
    except ai.AiError as error:
        raise ApiError(502, "图片识别失败：%s" % error, "vision_failed")

    validation = None
    if task == "meal":
        result = normalize_meal_result(raw)
        clamped = validator.clamp_meal_items(result.get("foods") or [])
        result["foods"] = clamped["foods"]
        if clamped["foods"] and not result["total"].get("kcal"):
            result["total"] = clamped["total"]
    elif task == "bp_meter":
        result = normalize_bp_meter_result(raw)
        member_hint = clean_text(ctx.body.get("member"), "member", 30) or "本人"
        recent_bp = _recent_bp_for_member(ctx.conn, ctx.user_id, member_hint)
        validation = validator.validate_bp(
            result.get("systolic"),
            result.get("diastolic"),
            pulse=result.get("pulse"),
            recent_readings=recent_bp,
            image_quality=result.get("imageQuality"),
            confidence=result.get("confidence"),
        )
    else:
        result = normalize_report_result(raw)
        if result.get("systolic") and result.get("diastolic"):
            recent_bp = _recent_bp_for_member(ctx.conn, ctx.user_id, "本人")
            validation = validator.validate_bp(
                result.get("systolic"),
                result.get("diastolic"),
                recent_readings=recent_bp,
            )

    _vision_bump(ctx.conn, ctx.user_id)

    return {
        "task": task,
        "result": result,
        "validation": validation,
        "configured": meta["configured"],
        "provider": meta["provider"],
        "model": meta["model"],
        "quotaLeft": max(0, VISION_DAILY_LIMIT - used - 1),
    }


# ==========================================================
# 写前校验、权威指南检索与异地家庭协同任务
# ==========================================================
COLLAB_STATUSES = ("pending_confirm", "pending_remind", "pending_call", "done")


def collab_task_json(row):
    return {
        "id": row["id"],
        "memberId": row["member_id"],
        "memberName": row["member_name"] or "",
        "title": row["title"],
        "category": row["category"] or "异常复核",
        "assignee": row["assignee"] or "子女",
        "status": row["status"] or "pending_confirm",
        "triggerSource": row["trigger_source"] or "manual",
        "relatedMetric": row["related_metric"] or "",
        "feedback": row["feedback"] or "",
        "createdAt": row["created_at"] or "",
        "updatedAt": row["updated_at"] or "",
    }


@route("POST", "/api/vitals/validate-bp", auth_required=False)
def vitals_validate_bp(ctx):
    body = ctx.body or {}
    recent = body.get("recentReadings")
    if recent is None and ctx.user is not None:
        recent = _recent_bp_for_member(ctx.conn, ctx.user["id"], body.get("member"))
    result = validator.validate_bp(
        body.get("systolic"),
        body.get("diastolic"),
        pulse=body.get("pulse"),
        recent_readings=recent,
        image_quality=body.get("imageQuality"),
        confidence=body.get("confidence"),
    )
    return {"validation": result}


@route("GET", "/api/guidelines/search", auth_required=False)
def guidelines_search(ctx):
    q = query_value(ctx, "q") or ""
    items = guidelines.retrieve_guidelines(q, "", top_k=4)
    return {"guidelines": items}


@route("GET", "/api/collab/tasks")
def collab_tasks_list(ctx):
    rows = ctx.conn.execute(
        "SELECT * FROM collab_tasks WHERE user_id = ? "
        "ORDER BY CASE status WHEN 'done' THEN 1 ELSE 0 END, updated_at DESC",
        (ctx.user_id,),
    ).fetchall()
    return {"tasks": [collab_task_json(row) for row in rows]}


@route("POST", "/api/collab/tasks")
def collab_task_create(ctx):
    title = clean_text(ctx.body.get("title"), "title", 120, required=True)
    member_id = clean_text(ctx.body.get("memberId"), "memberId", 40) or None
    member_name = clean_text(ctx.body.get("memberName"), "memberName", 30) or ""
    category = clean_text(ctx.body.get("category"), "category", 20) or "异常复核"
    assignee = clean_text(ctx.body.get("assignee"), "assignee", 30) or "子女"
    status = clean_text(ctx.body.get("status"), "status", 24) or "pending_confirm"
    if status not in COLLAB_STATUSES:
        status = "pending_confirm"
    trigger_source = clean_text(ctx.body.get("triggerSource"), "triggerSource", 30) or "manual"
    related_metric = clean_text(ctx.body.get("relatedMetric"), "relatedMetric", 80) or ""
    feedback = clean_text(ctx.body.get("feedback"), "feedback", 200) or ""

    task_id = "ct" + db.new_id()
    now = db.now()
    ctx.conn.execute(
        "INSERT INTO collab_tasks(id, user_id, member_id, member_name, title, category, "
        "assignee, status, trigger_source, related_metric, feedback, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, ctx.user_id, member_id, member_name, title, category,
         assignee, status, trigger_source, related_metric, feedback, now, now),
    )
    row = ctx.conn.execute("SELECT * FROM collab_tasks WHERE id = ?", (task_id,)).fetchone()
    return 201, {"task": collab_task_json(row)}


@route("PATCH", "/api/collab/tasks/<task_id>")
def collab_task_update(ctx):
    task_id = ctx.params["task_id"]
    row = ctx.conn.execute(
        "SELECT * FROM collab_tasks WHERE id = ? AND user_id = ?", (task_id, ctx.user_id)
    ).fetchone()
    if row is None:
        raise ApiError(404, "协同任务不存在")

    status = row["status"]
    if "status" in ctx.body:
        cand = clean_text(ctx.body.get("status"), "status", 24)
        if cand not in COLLAB_STATUSES:
            raise ApiError(400, "无效的任务状态")
        status = cand
    feedback = clean_text(ctx.body.get("feedback"), "feedback", 200) if "feedback" in ctx.body else (row["feedback"] or "")
    assignee = clean_text(ctx.body.get("assignee"), "assignee", 30) if "assignee" in ctx.body else (row["assignee"] or "子女")

    now = db.now()
    ctx.conn.execute(
        "UPDATE collab_tasks SET status = ?, feedback = ?, assignee = ?, updated_at = ? "
        "WHERE id = ? AND user_id = ?",
        (status, feedback, assignee, now, task_id, ctx.user_id),
    )
    updated = ctx.conn.execute("SELECT * FROM collab_tasks WHERE id = ?", (task_id,)).fetchone()
    return {"task": collab_task_json(updated)}


@route("DELETE", "/api/collab/tasks/<task_id>")
def collab_task_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM collab_tasks WHERE id = ? AND user_id = ?",
        (ctx.params["task_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "协同任务不存在")
    return {"ok": True}


PLAN_RISK_LEVELS = ("低风险", "中风险", "高风险")


def normalize_report_plan(raw):
    """把模型返回的干预方案收敛到固定结构，避免前端渲染时再兜底。"""
    raw = raw if isinstance(raw, dict) else {}

    risks = []
    for item in (raw.get("risks") or [])[:5]:
        if not isinstance(item, dict):
            continue
        name = _short_text(item.get("name"), 20)
        if not name:
            continue
        risks.append({
            "name": name,
            "level": _short_text(item.get("level"), 8) or "需关注",
            "value": _short_text(item.get("value"), 24),
            "advice": _short_text(item.get("advice"), 80),
        })

    diet_raw = raw.get("diet") if isinstance(raw.get("diet"), dict) else {}
    meals = []
    for item in (diet_raw.get("meals") or [])[:4]:
        if not isinstance(item, dict):
            continue
        name = _short_text(item.get("name"), 10)
        if not name:
            continue
        foods = []
        for food in (item.get("items") or [])[:8]:
            text = _short_text(food, 30)
            if text:
                foods.append(text)
        meals.append({
            "name": name,
            "kcal": int(_bounded_float(item.get("kcal"), 0, 2000) or 0),
            "items": foods,
            "tip": _short_text(item.get("tip"), 50),
        })

    avoid = []
    for item in (diet_raw.get("avoid") or [])[:6]:
        text = _short_text(item, 20)
        if text:
            avoid.append(text)

    exercise_raw = raw.get("exercise") if isinstance(raw.get("exercise"), dict) else {}
    weekly = []
    for item in (exercise_raw.get("weekly") or [])[:6]:
        if not isinstance(item, dict):
            continue
        day = _short_text(item.get("day"), 8)
        if not day:
            continue
        weekly.append({
            "day": day,
            "type": _short_text(item.get("type"), 20),
            "duration": _short_text(item.get("duration"), 16),
            "note": _short_text(item.get("note"), 40),
        })

    caution = []
    for item in (exercise_raw.get("caution") or [])[:5]:
        text = _short_text(item, 50)
        if text:
            caution.append(text)

    citations = []
    for item in (raw.get("citations") or [])[:5]:
        text = _short_text(item, 40)
        if text:
            citations.append(text)
    if not citations:
        citations = ["《中国居民膳食指南(2022)》", "《内科学（第9版）》"]

    level = _short_text(raw.get("riskLevel"), 8)
    if level not in PLAN_RISK_LEVELS:
        level = "中风险" if risks else "低风险"

    return {
        "summary": _short_text(raw.get("summary"), 120),
        "riskLevel": level,
        "risks": risks,
        "diet": {
            "kcal": int(_bounded_float(diet_raw.get("kcal"), 0, 5000) or 0),
            "principle": _short_text(diet_raw.get("principle"), 60),
            "meals": meals,
            "avoid": avoid,
        },
        "exercise": {
            "goal": _short_text(exercise_raw.get("goal"), 60),
            "weekly": weekly,
            "caution": caution,
        },
        "citations": citations,
        "disclaimer": _short_text(raw.get("disclaimer"), 160) or
        "本建议仅用于健康管理，不构成医疗诊断；异常指标请遵医嘱复查。",
        "provider": _short_text(raw.get("_provider"), 20),
        "model": _short_text(raw.get("_model"), 40),
    }


def stream_report_plan(conn, user, body, emit):
    """体检报告解读的流式编排：OCR → Function Calling → 流式方案。

    emit(event, data) 由 app.py 写入 SSE；出错时直接抛出 ApiError / AiError。
    """
    image_url = str(body.get("imageUrl") or "").strip()
    filename = os.path.basename(image_url) if image_url.startswith("/uploads/") else ""
    if not filename:
        raise ApiError(400, "imageUrl 必须是本站上传的图片地址")

    row = conn.execute(
        "SELECT * FROM uploads WHERE filename = ? AND user_id = ?", (filename, user["id"])
    ).fetchone()
    if row is None:
        raise ApiError(404, "图片不存在或无权访问")

    path = os.path.join(db.UPLOAD_DIR, filename)
    if not os.path.isfile(path):
        raise ApiError(404, "图片文件已丢失，请重新上传")
    if os.path.getsize(path) > MAX_UPLOAD_BYTES:
        raise ApiError(413, "图片超过 12MB，请压缩后再试")
    if not ai.is_configured():
        raise ApiError(503, "尚未配置模型密钥，演示模式仍可完整体验", "ai_not_configured")

    used = _vision_count(conn, user["id"])
    if used >= VISION_DAILY_LIMIT:
        raise ApiError(429, "今天的解读次数已用完（每天 %d 次）" % VISION_DAILY_LIMIT,
                       "vision_quota")

    with open(path, "rb") as handle:
        data = handle.read()

    emit("stage", {"text": "正在调用视觉大模型进行 OCR 识别…"})
    try:
        raw, meta = ai.vision(data, row["mime"], "report")
    except ai.AiError as error:
        raise ApiError(502, "报告识别失败：%s" % error, "vision_failed")

    report = normalize_report_result(raw)
    abnormal = report.get("abnormal") or []
    emit("ocr", {"report": report})
    emit("stage", {
        "text": "检测到 %d 项异常指标，正在调用专家规则库…" % len(abnormal)
    })

    profile = read_profile(conn, user["id"])
    plan_raw = ai.stream_report_plan(report, profile, emit)
    plan = normalize_report_plan(plan_raw)
    _vision_bump(conn, user["id"])

    emit("plan", {
        "plan": plan,
        "report": report,
        "provider": meta["provider"],
        "model": meta["model"],
        "configured": True,
    })
    return plan


@route("POST", "/api/ai/food")
def ai_food(ctx):
    """按用户输入的食物名称估算热量，覆盖食物库以外的家常菜。

    同一份输入只估算一次并缓存，保证「同样的食物每次热量一样」。
    """
    text = clean_text(ctx.body.get("text"), "text", 200, required=True)
    cache_key = re.sub(r"[\s，,、;；/]+", "", text)
    cache = db.state_get(ctx.conn, ctx.user_id, "foodEstimateCache", None)
    cache = cache if isinstance(cache, dict) else {}
    cached = cache.get(cache_key)
    if isinstance(cached, dict) and cached.get("foods"):
        return {
            "foods": cached["foods"],
            "total": cached["total"],
            "provider": cached.get("provider") or "cache",
            "model": cached.get("model") or "",
            "cached": True,
        }

    if not ai.is_configured():
        raise ApiError(503, "尚未配置 AI 密钥，暂时无法自动估算热量", "ai_not_configured")

    try:
        raw, meta = ai.estimate_food(text)
    except ai.AiError as error:
        raise ApiError(502, "热量估算失败：%s" % error, "food_failed")

    foods = []
    seen = set()
    for item in (raw.get("foods") or [])[:8]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:24]
        if not name or name in seen:
            continue
        seen.add(name)
        foods.append({
            "name": name,
            "portion": str(item.get("portion") or "").strip()[:40] or "1 份",
            "kcal": round(_bounded_float(item.get("kcal"), 0, 3000) or 0, 1),
            "protein": round(_bounded_float(item.get("protein"), 0, 500) or 0, 1),
            "carb": round(_bounded_float(item.get("carb"), 0, 800) or 0, 1),
            "fat": round(_bounded_float(item.get("fat"), 0, 500) or 0, 1),
            "fiber": round(_bounded_float(item.get("fiber"), 0, 200) or 0, 1),
        })

    if not foods:
        raise ApiError(502, "没能估算出热量，请换一种说法再试", "food_failed")

    total = {key: round(sum(food[key] for food in foods), 1)
             for key in ("kcal", "protein", "carb", "fat", "fiber")}

    # 缓存本次结果：同一输入再次查询直接返回同样数值
    cache[cache_key] = {
        "foods": foods,
        "total": total,
        "provider": meta["provider"],
        "model": meta["model"],
        "at": db.now(),
    }
    if len(cache) > 300:
        newest = sorted(cache.items(), key=lambda pair: str(pair[1].get("at") or ""), reverse=True)[:300]
        cache = dict(newest)
    db.state_set(ctx.conn, ctx.user_id, "foodEstimateCache", cache)

    return {
        "foods": foods,
        "total": total,
        "provider": meta["provider"],
        "model": meta["model"],
    }


# ==========================================================
# 首次填写与饮食偏好
# ==========================================================
def clean_list(value, name, max_items=30, max_length=30):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ApiError(400, "参数 %s 需要是数组" % name)
    items = []
    for item in value[:max_items]:
        text = clean_text(item, name, max_length)
        if text:
            items.append(text)
    return items


def load_list(text):
    try:
        value = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def preference_json(row):
    if row is None:
        return {
            "sleepQuality": "一般",
            "exerciseFrequency": "每周 1-2 次",
            "goal": "减脂塑形",
            "conditions": [],
            "taste": "清淡",
            "dietType": "均衡饮食",
            "restrictions": [],
            "meals": "3 餐",
            "age": "",
        }
    return {
        "sleepQuality": row["sleep_quality"] or "",
        "exerciseFrequency": row["exercise_frequency"] or "",
        "goal": row["goal"] or "",
        "conditions": load_list(row["conditions"]),
        "taste": row["taste"] or "",
        "dietType": row["diet_type"] or "",
        "restrictions": load_list(row["restrictions"]),
        "meals": row["meals"] or "",
        "age": row["age"] or "",
    }


PREFERENCE_COLUMNS = {
    "sleepQuality": "sleep_quality",
    "exerciseFrequency": "exercise_frequency",
    "goal": "goal",
    "taste": "taste",
    "dietType": "diet_type",
    "meals": "meals",
    "age": "age",
}


@route("GET", "/api/preferences")
def preferences_get(ctx):
    row = ctx.conn.execute(
        "SELECT * FROM preferences WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    return {"preferences": preference_json(row)}


@route("PUT", "/api/preferences")
def preferences_update(ctx):
    updates = {}
    for key, column in PREFERENCE_COLUMNS.items():
        if key in ctx.body:
            updates[column] = clean_text(ctx.body[key], key, 40)
    if "conditions" in ctx.body:
        updates["conditions"] = json.dumps(
            clean_list(ctx.body["conditions"], "conditions"), ensure_ascii=False)
    if "restrictions" in ctx.body:
        updates["restrictions"] = json.dumps(
            clean_list(ctx.body["restrictions"], "restrictions"), ensure_ascii=False)

    row = ctx.conn.execute(
        "SELECT user_id FROM preferences WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    if row is None:
        ctx.conn.execute(
            "INSERT INTO preferences(user_id, updated_at) VALUES (?, ?)",
            (ctx.user_id, db.now()),
        )
    if updates:
        pairs = list(updates.items()) + [("updated_at", db.now())]
        assignments = ", ".join("%s = ?" % column for column, _value in pairs)
        ctx.conn.execute(
            "UPDATE preferences SET %s WHERE user_id = ?" % assignments,
            [value for _column, value in pairs] + [ctx.user_id],
        )

    row = ctx.conn.execute(
        "SELECT * FROM preferences WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    return {"preferences": preference_json(row)}


# ==========================================================
# 女性健康档案
# ==========================================================
@route("GET", "/api/female/profile")
def female_profile_get(ctx):
    row = ctx.conn.execute(
        "SELECT * FROM female_profiles WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    if row is None:
        return {"profile": {"periodDays": 5, "cycleDays": 28, "lastPeriodStart": "",
                            "periodEnd": ""}}
    return {"profile": {
        "periodDays": row["period_days"],
        "cycleDays": row["cycle_days"],
        "lastPeriodStart": row["last_period_start"] or "",
        "periodEnd": row["period_end"] or "",
    }}


@route("PUT", "/api/female/profile")
def female_profile_update(ctx):
    updates = {}
    if "periodDays" in ctx.body:
        updates["period_days"] = to_int(ctx.body["periodDays"], "periodDays", 1, 15)
    if "cycleDays" in ctx.body:
        updates["cycle_days"] = to_int(ctx.body["cycleDays"], "cycleDays", 15, 60)
    if "lastPeriodStart" in ctx.body:
        updates["last_period_start"] = clean_date(
            ctx.body["lastPeriodStart"], "lastPeriodStart", default="")
    if "periodEnd" in ctx.body:
        updates["period_end"] = clean_date(
            ctx.body["periodEnd"], "periodEnd", default="")

    row = ctx.conn.execute(
        "SELECT user_id FROM female_profiles WHERE user_id = ?", (ctx.user_id,)
    ).fetchone()
    if row is None:
        ctx.conn.execute(
            "INSERT INTO female_profiles(user_id, updated_at) VALUES (?, ?)",
            (ctx.user_id, db.now()),
        )
    if updates:
        pairs = list(updates.items()) + [("updated_at", db.now())]
        assignments = ", ".join("%s = ?" % column for column, _value in pairs)
        ctx.conn.execute(
            "UPDATE female_profiles SET %s WHERE user_id = ?" % assignments,
            [value for _column, value in pairs] + [ctx.user_id],
        )

    return female_profile_get(ctx)


def female_status_json(row):
    return {"date": row["date"], "tags": load_list(row["tags"]), "note": row["note"] or "",
            "flow": row["flow"] or "", "color": row["color"] or "", "pain": row["pain"] or ""}


@route("GET", "/api/female/status")
def female_status_list(ctx):
    cutoff = day_cutoff(query_value(ctx, "days", 90))
    rows = ctx.conn.execute(
        "SELECT * FROM female_status WHERE user_id = ? AND date >= ? ORDER BY date DESC",
        (ctx.user_id, cutoff),
    ).fetchall()
    return {"records": [female_status_json(row) for row in rows]}


@route("POST", "/api/female/status")
def female_status_save(ctx):
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    tags = clean_list(ctx.body.get("tags"), "tags", 20, 20)
    note = clean_text(ctx.body.get("note"), "note", 200)
    flow = clean_text(ctx.body.get("flow"), "flow", 20)
    color = clean_text(ctx.body.get("color"), "color", 20)
    pain = clean_text(ctx.body.get("pain"), "pain", 20)

    ctx.conn.execute(
        "INSERT INTO female_status(user_id, date, tags, note, flow, color, pain, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET tags = excluded.tags, note = excluded.note, "
        "flow = excluded.flow, color = excluded.color, pain = excluded.pain",
        (ctx.user_id, date, json.dumps(tags, ensure_ascii=False), note, flow, color, pain, db.now()),
    )
    return {"record": {"date": date, "tags": tags, "note": note,
                       "flow": flow, "color": color, "pain": pain}}


@route("DELETE", "/api/female/status/<date>")
def female_status_delete(ctx):
    date = clean_date(ctx.params["date"])
    cursor = ctx.conn.execute(
        "DELETE FROM female_status WHERE user_id = ? AND date = ?", (ctx.user_id, date)
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "这一天没有状态记录")
    return {"ok": True}


# ==========================================================
# 体检报告
# ==========================================================
def report_json(row):
    return {
        "id": row["id"],
        "date": row["date"],
        "weight": row["weight"],
        "fat": row["fat"],
        "systolic": row["systolic"],
        "diastolic": row["diastolic"],
        "glucose": row["glucose"],
        "imageUrl": row["image_url"] or "",
    }


def optional_number(body, key, minimum, maximum):
    if body.get(key) in (None, ""):
        return None
    return round(to_float(body[key], key, minimum, maximum), 1)


@route("GET", "/api/reports")
def report_list(ctx):
    cutoff = day_cutoff(query_value(ctx, "days", 365))
    rows = ctx.conn.execute(
        "SELECT * FROM report_records WHERE user_id = ? AND date >= ? ORDER BY date DESC",
        (ctx.user_id, cutoff),
    ).fetchall()
    return {"records": [report_json(row) for row in rows]}


@route("POST", "/api/reports")
def report_create(ctx):
    date = clean_date(ctx.body.get("date"), "date", default=db.today())
    values = {
        "weight": optional_number(ctx.body, "weight", 20, 200),
        "fat": optional_number(ctx.body, "fat", 0, 70),
        "systolic": optional_number(ctx.body, "systolic", 40, 300),
        "diastolic": optional_number(ctx.body, "diastolic", 20, 200),
        "glucose": optional_number(ctx.body, "glucose", 1, 40),
    }
    if not any(value is not None for value in values.values()):
        raise ApiError(400, "至少填写一项体检指标")
    if values["systolic"] is not None and values["diastolic"] is not None \
            and values["diastolic"] >= values["systolic"]:
        raise ApiError(400, "舒张压应小于收缩压")
    image_url = clean_text(ctx.body.get("imageUrl"), "imageUrl", 500)

    cursor = ctx.conn.execute(
        "INSERT INTO report_records(user_id, date, weight, fat, systolic, diastolic, glucose, "
        "image_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ctx.user_id, date, values["weight"], values["fat"], values["systolic"],
         values["diastolic"], values["glucose"], image_url, db.now()),
    )
    return 201, {"record": dict(values, id=cursor.lastrowid, date=date, imageUrl=image_url)}


@route("DELETE", "/api/reports/<record_id>")
def report_delete(ctx):
    cursor = ctx.conn.execute(
        "DELETE FROM report_records WHERE id = ? AND user_id = ?",
        (ctx.params["record_id"], ctx.user_id),
    )
    if cursor.rowcount == 0:
        raise ApiError(404, "体检记录不存在")
    return {"ok": True}


# ==========================================================
# 数据迁移与备份
# 前端此前把数据存在 localStorage，登录后可用 import 一次性迁移到数据库
# ==========================================================
def safe_float(value, minimum=None, maximum=None, precision=1):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return round(number, precision)


def safe_text(value, limit=200, default=""):
    text = str(value if value is not None else "").strip()[:limit]
    return text or default


def safe_int(value, minimum=0, maximum=1000000, default=0):
    number = safe_float(value, minimum, maximum)
    return int(number) if number is not None else default


def safe_day(value, default=None):
    text = str(value or "").strip()[:19]
    for fmt in DATE_FORMATS:
        try:
            datetime.strptime(text, fmt)
            return text
        except ValueError:
            continue
    return default


@route("POST", "/api/sync/import")
def sync_import(ctx):
    body = ctx.body
    conn = ctx.conn
    uid = ctx.user_id
    counts = {}

    if to_bool(body.get("replace", True)):
        for table in ("weight_records", "vital_records", "meal_records", "sport_records",
                      "mood_records", "sleep_records", "reminders", "quick_reminders",
                      "family_records", "family_members", "report_records",
                      "female_status", "female_profiles", "preferences"):
            conn.execute("DELETE FROM %s WHERE user_id = ?" % table, (uid,))

    # ---- 个人档案 ----
    profile = body.get("profile") or {}
    if isinstance(profile, dict) and profile:
        values = {}
        for key, column in PROFILE_COLUMNS.items():
            if key not in profile or key == "avatarImage":
                continue
            if key == "avatar":
                values["avatar"] = safe_int(profile[key], 0, 99)
            elif key in ("height", "weight"):
                number = safe_float(profile[key], 0, 500)
                if number is not None:
                    values[column] = number
            else:
                values[column] = safe_text(profile[key], 50)
        if "avatarImage" in profile:
            image = profile.get("avatarImage")
            if image in (None, ""):
                # 用户从自定义头像切回预设头像时，需要清掉旧图片
                values["avatar_image"] = None
            else:
                text = str(image)
                if text.startswith("data:image/") and len(text) < 2_000_000:
                    values["avatar_image"] = text

        if conn.execute("SELECT user_id FROM profiles WHERE user_id = ?", (uid,)).fetchone() is None:
            conn.execute("INSERT INTO profiles(user_id, updated_at) VALUES (?, ?)", (uid, db.now()))
        if values:
            pairs = list(values.items()) + [("updated_at", db.now())]
            conn.execute(
                "UPDATE profiles SET %s WHERE user_id = ?"
                % ", ".join("%s = ?" % column for column, _value in pairs),
                [value for _column, value in pairs] + [uid],
            )
        counts["profile"] = 1

    # ---- 体重趋势 ----
    imported = 0
    for item in body.get("weightHistory") or []:
        if not isinstance(item, dict):
            continue
        date = safe_day(item.get("date"), db.today())
        weight = safe_float(item.get("weight"), 20, 200)
        if date is None or weight is None:
            continue
        conn.execute(
            "INSERT INTO weight_records(user_id, date, weight, created_at) VALUES (?, ?, ?, ?)",
            (uid, date[:10], weight, db.now()),
        )
        imported += 1
    counts["weight"] = imported

    # ---- 体征历史 ----
    imported = 0
    vitals = body.get("vitalsHistory") or {}
    if isinstance(vitals, dict):
        for vital_type, items in vitals.items():
            if vital_type not in VITAL_TYPES and vital_type != "weight":
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                date = safe_day(item.get("date"))
                if date is None:
                    continue
                conn.execute(
                    "INSERT INTO vital_records(user_id, type, date, value, value2, text, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, ?, ?)",
                    (uid, vital_type, date, safe_text(item.get("text"), 100), db.now()),
                )
                imported += 1
    counts["vitals"] = imported

    # ---- 最新血压 / 血糖 / 活动水平 ----
    bp = body.get("bp")
    if isinstance(bp, dict):
        systolic = safe_float(bp.get("systolic"), 40, 300)
        diastolic = safe_float(bp.get("diastolic"), 20, 200)
        if systolic is not None and diastolic is not None and diastolic < systolic:
            db.state_set(conn, uid, "bp", {"systolic": systolic, "diastolic": diastolic,
                                           "date": db.now()[:16]})
    glucose = safe_float(body.get("glucose"), 1, 40)
    if glucose is not None:
        db.state_set(conn, uid, "glucose", {"value": glucose, "date": db.now()[:16]})
    # 活动水平需要保留 3 位小数（1.375 / 1.55 等），否则回填时无法匹配下拉选项
    activity = safe_float(body.get("dietActivity"), 0.9, 2.5, precision=3)
    if activity is not None:
        db.state_set(conn, uid, "dietActivity", activity)

    # ---- 变美计划的目标设置（表单输入，不属于计算结果）----
    beauty = body.get("beautyPlan")
    if isinstance(beauty, dict) and beauty:
        target_weight = safe_float(beauty.get("targetWeight"), 20, 300)
        if target_weight is not None:
            done_map = {}
            done = beauty.get("done")
            if isinstance(done, dict):
                for key, value in list(done.items())[:400]:
                    day = safe_day(key)
                    if day:
                        done_map[day] = bool(value)
            db.state_set(conn, uid, "beautyPlan", {
                "type": safe_text(beauty.get("type"), 20, "健身减脂"),
                "targetWeight": target_weight,
                "weeks": safe_int(beauty.get("weeks"), 2, 52, 12),
                "times": safe_int(beauty.get("times"), 2, 7, 4),
                "startWeight": safe_float(beauty.get("startWeight"), 20, 300),
                "done": done_map,
            })

    # ---- 饮食记录 ----
    imported = 0
    for item in body.get("mealLog") or []:
        if not isinstance(item, dict):
            continue
        text = safe_text(item.get("text"), 100)
        if not text:
            continue
        date = safe_day(item.get("date"), db.today())
        conn.execute(
            "INSERT INTO meal_records(user_id, date, meal, text, kcal, protein, carb, fat, fiber, "
            "image, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, (date or db.today())[:10], safe_text(item.get("meal"), 10, "加餐"), text,
             safe_float(item.get("kcal"), 0, 5000) or 0,
             safe_float(item.get("protein"), 0, 1000) or 0,
             safe_float(item.get("carb"), 0, 1000) or 0,
             safe_float(item.get("fat"), 0, 1000) or 0,
             safe_float(item.get("fiber"), 0, 500) or 0,
             safe_text(item.get("image"), 500) or None, db.now()),
        )
        imported += 1
    counts["meals"] = imported

    # ---- 运动目标与每日数据 ----
    sport = body.get("sport") or {}
    if isinstance(sport, dict):
        goal = sport.get("goal") or {}
        kcal = safe_int(goal.get("kcal"), 1, 10000)
        steps = safe_int(goal.get("steps"), 1, 200000)
        minutes = safe_int(goal.get("minutes"), 1, 1440)
        if kcal and steps and minutes:
            conn.execute(
                "INSERT INTO sport_goals(user_id, kcal, steps, minutes, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET kcal = excluded.kcal, steps = excluded.steps, "
                "minutes = excluded.minutes, updated_at = excluded.updated_at",
                (uid, kcal, steps, minutes, db.now()),
            )

        imported = 0
        history = sport.get("history") or {}
        if isinstance(history, dict):
            for date, item in history.items():
                day = safe_day(date)
                if day is None or not isinstance(item, dict):
                    continue
                conn.execute(
                    "INSERT INTO sport_records(user_id, date, kcal, steps, minutes, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id, date) DO UPDATE SET kcal = excluded.kcal, "
                    "steps = excluded.steps, minutes = excluded.minutes",
                    (uid, day[:10], int(safe_float(item.get("kcal"), 0, 10000) or 0),
                     int(safe_float(item.get("steps"), 0, 200000) or 0),
                     int(safe_float(item.get("minutes"), 0, 1440) or 0), db.now()),
                )
                imported += 1
        counts["sport"] = imported

    # ---- 心情 ----
    imported = 0
    mood_log = body.get("moodLog") or {}
    if isinstance(mood_log, dict):
        for date, item in mood_log.items():
            day = safe_day(date)
            if day is None or not isinstance(item, dict):
                continue
            mood = safe_text(item.get("mood"), 10)
            if mood not in MOODS:
                continue
            conn.execute(
                "INSERT INTO mood_records(user_id, date, mood, note, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, date) DO UPDATE SET mood = excluded.mood, note = excluded.note",
                (uid, day[:10], mood, safe_text(item.get("note"), 500), db.now()),
            )
            imported += 1
    counts["mood"] = imported

    # ---- 睡眠记录 ----
    imported = 0
    for item in body.get("sleepLog") or []:
        if not isinstance(item, dict):
            continue
        day = safe_day(item.get("date"))
        if day is None:
            continue
        conn.execute(
            "INSERT INTO sleep_records(user_id, date, hours, quality, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, date) DO UPDATE SET hours = excluded.hours, "
            "quality = excluded.quality, note = excluded.note",
            (uid, day[:10], safe_float(item.get("hours"), 0, 24) or 0,
             safe_text(item.get("quality"), 20), safe_text(item.get("note"), 200), db.now()),
        )
        imported += 1
    counts["sleep"] = imported

    # ---- 体检报告 ----
    imported = 0
    for item in body.get("reports") or []:
        if not isinstance(item, dict):
            continue
        day = safe_day(item.get("date"), db.today())
        values = {
            "weight": safe_float(item.get("weight"), 20, 200),
            "fat": safe_float(item.get("fat"), 0, 70),
            "systolic": safe_float(item.get("systolic"), 40, 300),
            "diastolic": safe_float(item.get("diastolic"), 20, 200),
            "glucose": safe_float(item.get("glucose"), 1, 40),
        }
        if all(value is None for value in values.values()):
            continue
        conn.execute(
            "INSERT INTO report_records(user_id, date, weight, fat, systolic, diastolic, "
            "glucose, image_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, (day or db.today())[:10], values["weight"], values["fat"],
             values["systolic"], values["diastolic"], values["glucose"],
             safe_text(item.get("imageUrl"), 500) or None, db.now()),
        )
        imported += 1
    counts["reports"] = imported

    # ---- 女性健康档案：周期设置 + 每日状态 ----
    female = body.get("female") or {}
    if isinstance(female, dict):
        female_profile = female.get("profile") or {}
        conn.execute(
            "INSERT INTO female_profiles(user_id, period_days, cycle_days, last_period_start, "
            "period_end, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET period_days = excluded.period_days, "
            "cycle_days = excluded.cycle_days, last_period_start = excluded.last_period_start, "
            "period_end = excluded.period_end, updated_at = excluded.updated_at",
            (uid, safe_int(female_profile.get("periodDays"), 1, 15, 5),
             safe_int(female_profile.get("cycleDays"), 15, 60, 28),
             safe_text(female_profile.get("lastPeriodStart"), 10),
             safe_text(female_profile.get("periodEnd"), 10), db.now()),
        )

        imported = 0
        for item in female.get("status") or []:
            if not isinstance(item, dict):
                continue
            day = safe_day(item.get("date"))
            tags = item.get("tags")
            if day is None or not isinstance(tags, list):
                continue
            conn.execute(
                "INSERT INTO female_status(user_id, date, tags, note, flow, color, pain, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, date) DO UPDATE SET tags = excluded.tags, "
                "note = excluded.note, flow = excluded.flow, color = excluded.color, "
                "pain = excluded.pain",
                (uid, day[:10], json.dumps([str(tag)[:20] for tag in tags], ensure_ascii=False),
                 safe_text(item.get("note"), 200), safe_text(item.get("flow"), 20),
                 safe_text(item.get("color"), 20), safe_text(item.get("pain"), 20), db.now()),
            )
            imported += 1
        counts["femaleStatus"] = imported

    # ---- 饮食与健康偏好 ----
    preferences = body.get("preferences") or {}
    if isinstance(preferences, dict) and preferences:
        values = {}
        for key, column in PREFERENCE_COLUMNS.items():
            if key in preferences:
                values[column] = safe_text(preferences[key], 40)
        if "conditions" in preferences:
            conditions = preferences.get("conditions")
            values["conditions"] = json.dumps(
                [str(item)[:20] for item in conditions] if isinstance(conditions, list) else [],
                ensure_ascii=False)
        if "restrictions" in preferences:
            restrictions = preferences.get("restrictions")
            values["restrictions"] = json.dumps(
                [str(item)[:20] for item in restrictions] if isinstance(restrictions, list) else [],
                ensure_ascii=False)
        if values:
            pairs = list(values.items()) + [("updated_at", db.now())]
            conn.execute("INSERT OR IGNORE INTO preferences(user_id) VALUES (?)", (uid,))
            conn.execute(
                "UPDATE preferences SET %s WHERE user_id = ?"
                % ", ".join("%s = ?" % column for column, _value in pairs),
                [value for _column, value in pairs] + [uid],
            )
            counts["preferences"] = 1

    # ---- 家人档案（旧 ID 加用户前缀，避免跨账号冲突）----
    member_map = {}
    imported = 0
    for index, item in enumerate(body.get("familyMembers") or []):
        if not isinstance(item, dict):
            continue
        prefix = "m%d-" % uid
        old_id = safe_text(item.get("id"), 60, "m%d" % index)
        # 导出再导入时 id 已带前缀，先去重，避免前缀不断叠加
        if old_id.startswith(prefix):
            old_id = old_id[len(prefix):]
        new_id_value = prefix + old_id
        relation = safe_text(item.get("relation"), 20, "家人")
        conn.execute(
            "INSERT INTO family_members(id, user_id, relation, name, age, conditions, medications, "
            "emergency_name, emergency_phone, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (new_id_value, uid, relation, safe_text(item.get("name"), 30),
             int(safe_float(item.get("age"), 0, 150) or 0),
             safe_text(item.get("conditions"), 200), safe_text(item.get("medications"), 200),
             safe_text(item.get("emergencyName"), 50), safe_text(item.get("emergencyPhone"), 30),
             db.now(), db.now()),
        )
        member_map[old_id] = new_id_value
        imported += 1
    counts["familyMembers"] = imported

    # ---- 家人健康记录 ----
    imported = 0
    for index, item in enumerate(body.get("familyRecords") or []):
        if not isinstance(item, dict):
            continue
        member_id = member_map.get(safe_text(item.get("memberId"), 40))
        if not member_id:
            continue
        date = safe_day(item.get("date"), db.today())
        record_id = "f%d-%d" % (uid, index)
        conn.execute(
            "INSERT INTO family_records(id, user_id, member_id, type, date, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (record_id, uid, member_id, safe_text(item.get("type"), 20, "体检"),
             (date or db.today())[:10], safe_text(item.get("content"), 200), db.now()),
        )
        imported += 1
    counts["familyRecords"] = imported

    # ---- 关怀提醒 ----
    imported = 0
    for index, item in enumerate(body.get("reminders") or []):
        if not isinstance(item, dict):
            continue
        title = safe_text(item.get("title"), 60)
        date = safe_day(item.get("date"))
        if not title or date is None:
            continue
        old_member = safe_text(item.get("memberId"), 40)
        reminder_id = "r%d-%d" % (uid, index)
        conn.execute(
            "INSERT INTO reminders(id, user_id, member_id, title, date, done, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (reminder_id, uid, member_map.get(old_member), title, date[:10],
             1 if to_bool(item.get("done")) else 0, db.now(), db.now()),
        )
        imported += 1
    counts["reminders"] = imported

    # ---- 常用提醒 ----
    imported = 0
    existing = {row["text"] for row in conn.execute(
        "SELECT text FROM quick_reminders WHERE user_id = ?", (uid,))}
    sort = conn.execute(
        "SELECT COALESCE(MAX(sort), -1) + 1 AS next FROM quick_reminders WHERE user_id = ?",
        (uid,),
    ).fetchone()["next"]
    for index, item in enumerate(body.get("quickReminders") or []):
        if not isinstance(item, dict):
            continue
        label = safe_text(item.get("label"), 30)
        text = safe_text(item.get("text"), 100) or label
        if not text or text in existing:
            continue
        conn.execute(
            "INSERT INTO quick_reminders(id, user_id, label, text, sort, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("q%d-%d" % (uid, index), uid, label or text, text, sort, db.now()),
        )
        existing.add(text)
        sort += 1
        imported += 1
    counts["quickReminders"] = imported

    # ---- 异地家庭协同任务 ----
    imported = 0
    if isinstance(body.get("collabTasks"), list):
        conn.execute("DELETE FROM collab_tasks WHERE user_id = ?", (uid,))
        for index, item in enumerate(body.get("collabTasks") or []):
            if not isinstance(item, dict):
                continue
            title = safe_text(item.get("title"), 120)
            if not title:
                continue
            old_member = safe_text(item.get("memberId"), 40)
            status = safe_text(item.get("status"), 24, "pending_confirm")
            if status not in COLLAB_STATUSES:
                status = "pending_confirm"
            task_id = "ct%d-%d" % (uid, index)
            now = db.now()
            conn.execute(
                "INSERT INTO collab_tasks(id, user_id, member_id, member_name, title, category, "
                "assignee, status, trigger_source, related_metric, feedback, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, uid, member_map.get(old_member) or old_member or None,
                 safe_text(item.get("memberName"), 30), title,
                 safe_text(item.get("category"), 20, "异常复核"),
                 safe_text(item.get("assignee"), 30, "子女"), status,
                 safe_text(item.get("triggerSource"), 30, "manual"),
                 safe_text(item.get("relatedMetric"), 80),
                 safe_text(item.get("feedback"), 200),
                 safe_text(item.get("createdAt"), 24) or now,
                 safe_text(item.get("updatedAt"), 24) or now),
            )
            imported += 1
    counts["collabTasks"] = imported

    return {"ok": True, "imported": counts}


@route("GET", "/api/sync/export")
def sync_export(ctx):
    """导出当前账号的全部业务数据，便于换机或备份。"""
    conn = ctx.conn
    uid = ctx.user_id

    weight_rows = conn.execute(
        "SELECT * FROM weight_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    vital_rows = conn.execute(
        "SELECT type, date, text FROM vital_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    vitals = {name: [] for name in VITAL_TYPES + ("weight",)}
    for row in vital_rows:
        vitals[row["type"]].append({"date": row["date"], "text": row["text"] or ""})

    meal_rows = conn.execute(
        "SELECT * FROM meal_records WHERE user_id = ? ORDER BY date, id", (uid,)
    ).fetchall()
    mood_rows = conn.execute(
        "SELECT * FROM mood_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    sport_rows = conn.execute(
        "SELECT * FROM sport_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    sleep_rows = conn.execute(
        "SELECT * FROM sleep_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    member_rows = conn.execute(
        "SELECT * FROM family_members WHERE user_id = ? ORDER BY created_at", (uid,)
    ).fetchall()
    record_rows = conn.execute(
        "SELECT * FROM family_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    reminder_rows = conn.execute(
        "SELECT * FROM reminders WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    quick_rows = conn.execute(
        "SELECT * FROM quick_reminders WHERE user_id = ? ORDER BY sort", (uid,)
    ).fetchall()
    report_rows = conn.execute(
        "SELECT * FROM report_records WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()
    collab_rows = conn.execute(
        "SELECT * FROM collab_tasks WHERE user_id = ? ORDER BY updated_at DESC", (uid,)
    ).fetchall()

    profile_row = read_profile(conn, uid)
    preference_row = conn.execute(
        "SELECT * FROM preferences WHERE user_id = ?", (uid,)
    ).fetchone()
    female_row = conn.execute(
        "SELECT * FROM female_profiles WHERE user_id = ?", (uid,)
    ).fetchone()
    female_rows = conn.execute(
        "SELECT * FROM female_status WHERE user_id = ? ORDER BY date", (uid,)
    ).fetchall()

    return {
        "exportedAt": db.now(),
        "user": auth.public_user(ctx.user),
        "profile": profile_json(profile_row),
        "preferences": preference_json(preference_row),
        "settings": {
            "dietActivity": db.state_get(conn, uid, "dietActivity", 1.375),
            "bp": db.state_get(conn, uid, "bp"),
            "glucose": db.state_get(conn, uid, "glucose"),
            "beautyPlan": db.state_get(conn, uid, "beautyPlan"),
        },
        "weightHistory": [weight_json(row) for row in weight_rows],
        "vitalsHistory": vitals,
        "mealLog": [meal_json(row) for row in meal_rows],
        "moodLog": {row["date"]: {"mood": row["mood"], "note": row["note"] or ""}
                    for row in mood_rows},
        "sleepLog": [sleep_json(row) for row in sleep_rows],
        "sport": {
            "goal": sport_goal(conn, uid),
            "history": {row["date"]: {"kcal": row["kcal"], "steps": row["steps"],
                                      "minutes": row["minutes"]} for row in sport_rows},
        },
        "familyMembers": [member_json(row) for row in member_rows],
        "familyRecords": [family_record_json(row) for row in record_rows],
        "reminders": [reminder_json(row) for row in reminder_rows],
        "quickReminders": [quick_json(row) for row in quick_rows],
        "collabTasks": [collab_task_json(row) for row in collab_rows],
        "reports": [report_json(row) for row in report_rows],
        "female": {
            "profile": {
                "periodDays": female_row["period_days"] if female_row else 5,
                "cycleDays": female_row["cycle_days"] if female_row else 28,
                "lastPeriodStart": (female_row["last_period_start"] or "") if female_row else "",
                "periodEnd": (female_row["period_end"] or "") if female_row else "",
            },
            "status": [female_status_json(row) for row in female_rows],
        },
    }
