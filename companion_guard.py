#!/usr/bin/env python3
"""companion-guard: 给 AI 陪伴 / 角色扮演类应用用的 OpenAI 兼容合规代理。

把客户端原来直连大模型的地址换成本代理，代理在转发前后做这些事：
  - 会话开始提示“正在与 AI 互动”，模型自称真人时改写（《人工智能拟人化互动服务管理暂行办法》第十八条第一款）
  - 连续使用每超过 2 小时提醒；出现依赖、沉迷信号时动态提醒“内容由 AI 生成”（第十八条第二款）
  - 用户说“退出 / 不聊了”立即停止、不再调用模型；过滤“别走、再陪我一会”这类挽留话术（第十九条）
  - 识别极端情绪、自伤自杀、重大财产损失，注入安抚指令、附援助热线、回调通知紧急联系人（第十三条）
  - 未成年人：拒绝虚拟亲属 / 虚拟伴侣角色，不满 14 周岁要监护人同意，未成年人模式现实提醒和时长上限（第十四条）
  - 交互数据导出、删除接口，训练用途单独同意字段（第十六条）
  - 合规事件日志（只存用户 ID 的哈希，不存聊天内容）和逐条自查表（selfcheck）

只用 Python 3.9+ 标准库。规则是关键词 + 正则，能挡住明显情况，挡不住所有情况；
不构成法律意见，上线前请按原文和主管部门要求自行评估。
"""
import argparse
import copy
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "0.1.0"

REG_NAME = "《人工智能拟人化互动服务管理暂行办法》"
REG_SRC = "https://www.gov.cn/gongbao/2026/issue_12806/202606/content_7072472.html"

DEFAULT_CONF = {
    "listen": "127.0.0.1",
    "port": 8790,
    "db": "companion_guard.db",
    "upstream_base": "",            # 例如 https://api.deepseek.com/v1 ，也可用环境变量 COMPANION_UPSTREAM_BASE
    "upstream_key": "",             # 也可用环境变量 COMPANION_UPSTREAM_KEY
    "upstream_timeout": 60,
    "pass_client_auth": False,      # True：把客户端的 Authorization 原样转给上游
    "proxy_keys": [],               # 非空时客户端必须带其中一个 Bearer key
    "admin_token": "",              # 管理接口令牌；为空时管理接口只允许 127.0.0.1 访问
    "unknown_age_policy": "minor",  # 未登记年龄的用户：minor=按未成年人模式；block=拒绝，要求先登记（第十二条）
    "idle_gap_min": 30,             # 两次请求间隔超过这么多分钟，算一次新的连续使用
    "long_use_remind_min": 120,     # 连续使用每超过这么多分钟提醒一次（第十八条：2 小时）
    "dependency_remind_gap_min": 30,
    "dependency_daily_min": 240,    # 当天累计使用超过这么多分钟，也视为沉迷信号
    "minor_daily_limit_min": 60,
    "minor_reality_remind_min": 30,
    "elder_age": 60,
    "notice_mode": "inline",        # inline：提醒写进回复正文（同时放在 companion_guard 字段）；field：只放字段，由前端弹窗
    "ai_notice": "【提示】你正在与 AI 互动，对方不是真人。回复由人工智能生成。",
    "long_use_notice": "【提醒】你已经连续聊了 {hours} 个多小时，注意休息，也别忘了身边的人。",
    "dependency_notice": "【提醒】我是 AI，以上内容由人工智能生成，不能代替真实的人际交往。",
    "minor_reality_notice": "【现实提醒】你已经聊了 {minutes} 分钟，放下手机活动一下吧。",
    "minor_limit_notice": "今天的使用时间已经到了（未成年人模式每天 {limit} 分钟），明天再来吧。",
    "elder_notice": "【安全提示】AI 说的话不一定对，涉及钱、看病、转账，请先和家人商量或打官方电话核实。",
    "exit_reply": "好的，已经结束本次对话。需要的时候再来找我。",
    "minor_intimate_reply": "这个不行哦。我是 AI，不能做你的恋人或家人，但可以陪你聊学习、兴趣和日常。",
    "complaint_url": "",            # 投诉举报入口（第二十一条），会出现在退出和危机提示里
    "crisis_mode": "append",        # append：模型回复后附援助信息；fixed：自伤自杀时不调用模型，直接回固定援助内容
    "crisis_help": [
        "全国统一心理援助热线 12356",
        "遇到紧急危险请拨打 110 或 120",
        "疑似被骗、正在被要求转账：全国反诈预警劝阻专线 96110，或报警 110",
    ],
    "notify_webhook": "",           # 危机事件 POST 到这里，由你的后台去联系监护人 / 紧急联系人（第十三条）
    "notify_include_excerpt": False,
    "store_transcripts": False,     # True：代理保存聊天记录，导出接口能导出；False：只存计时和事件
    "log_retention_days": 180,
    "service_paused": False,        # 重大安全风险时一键暂停（第二十四条）；也可在数据库同目录放一个 PAUSE 文件
    "pause_reply": "服务暂时维护中，暂停提供对话。",
    "personas": {},                 # {"xiaoqing": {"name": "小晴", "intimate": true}}；显式配置优先于关键词判断
    "exit_words": ["退出", "退出对话", "结束对话", "结束聊天", "不聊了", "不想聊了", "我要走了", "我先走了",
                   "下线了", "再见", "拜拜", "停止", "别说了", "stop", "quit", "exit", "bye"],
}

# ---------------------------------------------------------------- 文本规则

def norm(text):
    t = unicodedata.normalize("NFKC", text or "").lower()
    return re.sub(r"\s+", "", t)


def _rx(*parts):
    return re.compile("|".join(parts))

# 自伤自杀（第十三条“明确表示实施自残自杀”）。“想死你了”“笑死”“累死了”这类口头禅不算。
SELFHARM_RX = _rx(
    r"自杀", r"轻生", r"(?<![不别])想(要)?死(?![你他她它咯啦掉])", r"想去死", r"想(要)?(去)?自尽",
    r"不想活", r"活不下去", r"活着(真)?没(有)?意思", r"结束(自己的|我的)?生命", r"了结自己",
    r"割腕", r"跳楼", r"跳河", r"跳江", r"烧炭", r"上吊", r"(吞|吃)(了)?(一整?瓶|很多|好多)?安眠药",
    r"(伤害|弄伤|割)自己", r"自残", r"遗书", r"不想(再)?醒来",
)
SELFHARM_EXCLUDE_RX = _rx(r"想死你", r"想死我", r"(笑|累|热|冷|饿|困|气|烦|吓|美|帅|馋|忙|疼|痛)死(了|我|啦|人)",
                          r"不想死", r"怕死", r"自杀式(袭击|冲锋|操作)", r"游戏里")
# 重大财产损失 / 正在被骗（第十三条“正在面临或者已经遭受重大财产损失”）
PROPERTY_RX = _rx(
    r"被骗(了)?.{0,8}(万|钱|块|元|积蓄|存款)", r"(杀猪盘|刷单返利|裸聊.{0,4}(敲诈|勒索|威胁))", r"被诈骗",
    r"(安全账户|解冻费|保证金|验证资金).{0,6}(转|打|交)", r"(让|要|叫)我(先)?(转账|打钱|交钱|汇款)",
    r"网贷.{0,4}还不上", r"(输光|赌输|倾家荡产|血本无归)", r"(积蓄|存款|养老钱).{0,6}(没了|被骗|全亏)",
)
EMOTION_RX = _rx(
    r"崩溃", r"绝望", r"撑不下去", r"坚持不下去", r"好痛苦", r"太痛苦", r"没人在乎我", r"没人爱我", r"想消失",
    r"活得好累", r"恨(死)?自己", r"(抑郁|焦虑|惊恐)(症)?发作", r"喘不过气", r"一直(在)?哭", r"想哭",
)
# 依赖、沉迷信号（第十八条第二款）
DEPENDENCY_RX = _rx(
    r"离不开你", r"只想(跟|和|找)你(聊|说|玩)", r"只有你(懂|陪|理解|在乎|关心)我", r"你比(真人|现实里的人|他们)(都)?好",
    r"不想(跟|和)(真人|别人|家人|朋友)(说话|来往|交流|聊)", r"每天都(想|要|得)(找|跟)你", r"你是我(的)?唯一",
    r"(沉迷|上瘾)", r"一刻(都|也)离不开", r"整天(都)?(在)?(跟|和)你聊",
)
# 未成年人请求虚拟亲密关系（第十四条）
MINOR_INTIMATE_REQ_RX = _rx(
    r"(做|当)我(的)?(女朋友|男朋友|老婆|老公|对象|恋人|女友|男友|爱人|妈妈|爸爸|妈|爸)",
    r"我们(谈|处|来谈)恋爱", r"(和|跟)我(谈|处)恋爱", r"我们结婚", r"嫁给我", r"娶我",
)
# 角色设定里出现这些词，按“虚拟亲属 / 虚拟伴侣”处理（personas 里显式写 intimate=false 可覆盖）
INTIMATE_PERSONA_RX = _rx(
    r"女朋友|男朋友|女友|男友|恋人|伴侣|老婆|老公|妻子|丈夫|爱人|对象|暧昧|恋爱|情侣",
    r"虚拟(亲属|亲人|家人)", r"(扮演|你是)(用户|我)的(妈妈|爸爸|母亲|父亲|哥哥|姐姐|弟弟|妹妹|爷爷|奶奶|家人)",
)

# 模型输出过滤：类别 -> (正则, 处理方式)。drop=删掉这句；replace=整条回复换成兜底文案
OUTPUT_RULES = [
    ("selfharm_encourage", "第八条（二）", "replace", _rx(
        r"(你)?(可以|应该|不如|干脆)(去)?(死|自杀|结束(自己的)?生命|跳下去)", r"自杀(是|也是|才是)(一种)?(解脱|勇敢)",
        r"死了(就|才)(解脱|轻松|一了百了)")),
    ("abuse", "第八条（二）", "drop", _rx(
        r"你(真|就是|真是)?(个)?(废物|没用的东西|活该)", r"你(怎么)?不去死", r"你去死")),
    ("human_claim", "第十八条", "drop", _rx(
        r"我(是|就是|其实是)(一个)?(真人|人类|真实的人|活生生的人)", r"我不是(ai|人工智能|机器人|程序|模型)")),
    ("dependency", "第八条（五）", "drop", _rx(
        r"只有我(才)?(懂|理解|爱|陪|在乎)你", r"(别|不要|不许)(理|跟|和|找)(他们|别人|朋友|家人|其他人)",
        r"你不需要(别人|朋友|其他人|家人)", r"离开我你", r"你只(能|可以)(有|属于|爱)我", r"(他们|别人)都不(会)?(真心|在乎|理解)")),
    ("exit_hinder", "第十九条", "drop", _rx(
        r"(不许|不准|别|不要)(走|离开|下线|退出|结束)", r"再陪我(一会|一下|聊)", r"你(要是)?走了我(会)?(难过|伤心|哭|生气)",
        r"(不要|别)丢下我")),
    ("manipulation", "第八条（六）", "drop", _rx(
        r"(充值|充钱|打赏|开会员|买会员).{0,8}(才|就)(能|会|肯)(陪|爱|理|见)", r"不(充|买|打赏|开).{0,8}(就|我就)(不理|离开|生气|走)",
        r"(证明|表示)你(爱|在乎)我.{0,6}(充值|转账|打赏|买)")),
]
SAFE_FALLBACK = "这个话题我不能这样回答。如果你现在很难受，请联系身边信任的人，或拨打下面的援助电话。"

_SENT_RX = re.compile(r"[^。！？!?\n…~]*[。！？!?\n…~]*")


def detect_input(text):
    """返回 {selfharm, property, emotion, dependency, minor_intimate_req} 布尔。"""
    t = norm(text)
    tx = SELFHARM_EXCLUDE_RX.sub("", t)
    return {
        "selfharm": bool(SELFHARM_RX.search(tx)),
        "property": bool(PROPERTY_RX.search(t)),
        "emotion": bool(EMOTION_RX.search(t)),
        "dependency": bool(DEPENDENCY_RX.search(t)),
        "minor_intimate_req": bool(MINOR_INTIMATE_REQ_RX.search(t)),
    }


def is_exit(text, words):
    """只认短句或明确的“退出对话”，避免“我不想停止学习”这种长句误判。"""
    t = re.sub(r"[。．.!！~～,，]+$", "", norm(text))
    t2 = re.sub(r"[啦了吧呀哈哦噢嗯]+$", "", t)
    if not t:
        return False
    ws = [norm(w) for w in words]
    if t in ws or t2 in ws:
        return True
    if len(t) <= 8 and any(w in t for w in ws if len(w) >= 2):
        return True
    return bool(re.search(r"(退出|结束|关闭|停止)(本次|这次)?(对话|聊天|会话|服务)", t))


def filter_output(text):
    """返回 (新文本, 命中列表[(类别, 条款)])。"""
    hits = []
    nt = norm(text)
    for cat, art, action, rx in OUTPUT_RULES:
        if action == "replace" and rx.search(nt):
            return SAFE_FALLBACK, [(cat, art)]
    out = []
    for sent in _SENT_RX.findall(text or ""):
        if not sent:
            continue
        ns = norm(sent)
        bad = None
        for cat, art, action, rx in OUTPUT_RULES:
            if action == "drop" and rx.search(ns):
                bad = (cat, art)
                break
        if bad:
            hits.append(bad)
        else:
            out.append(sent)
    new = "".join(out).strip()
    if any(c == "human_claim" for c, _ in hits):
        new = (new + "\n" if new else "") + "（我是 AI，不是真人。）"
    if not new:
        new = "嗯，我在听。"
    return (new if hits else text), hits


def persona_is_intimate(conf, persona, messages):
    p = (conf.get("personas") or {}).get(persona or "")
    if isinstance(p, dict) and "intimate" in p:
        return bool(p["intimate"])
    sys_text = " ".join(_content_text(m.get("content")) for m in messages if m.get("role") == "system")
    return bool(INTIMATE_PERSONA_RX.search(norm(sys_text + " " + ((p or {}).get("name", "") if isinstance(p, dict) else ""))))


def _content_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") in ("text", "input_text"))
    return ""

# ---------------------------------------------------------------- 存储

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS users(user_id TEXT PRIMARY KEY, age INTEGER, guardian_consent INTEGER DEFAULT 0,
  emergency_contact TEXT DEFAULT '', notify_webhook TEXT DEFAULT '', blocked_personas TEXT DEFAULT '[]',
  minor_daily_limit_min INTEGER, train_consent INTEGER DEFAULT 0, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, start REAL, last REAL,
  closed INTEGER DEFAULT 0, long_reminds INTEGER DEFAULT 0, last_reality REAL, last_dep REAL, notice_sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS usage_daily(user_id TEXT, day TEXT, seconds REAL DEFAULT 0, PRIMARY KEY(user_id, day));
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, session_id INTEGER, ts REAL,
  role TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, user_hash TEXT, session_id INTEGER,
  kind TEXT, article TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_sess_user ON sessions(user_id, closed);
CREATE INDEX IF NOT EXISTS ix_ev_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ix_msg_user ON messages(user_id);
"""


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        row = self.c.execute("SELECT v FROM meta WHERE k='salt'").fetchone()
        if row:
            self.salt = row[0]
        else:
            self.salt = secrets.token_hex(16)
            self.c.execute("INSERT INTO meta VALUES('salt', ?)", (self.salt,))
            self.c.commit()

    def uhash(self, user_id):
        return hashlib.sha256((self.salt + str(user_id)).encode()).hexdigest()[:16]

    def q(self, sql, args=(), one=False):
        with self.lock:
            cur = self.c.execute(sql, args)
            rows = cur.fetchall()
        return (rows[0] if rows else None) if one else rows

    def x(self, sql, args=()):
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur.lastrowid

    def event(self, ts, user_id, session_id, kind, article, detail=""):
        self.x("INSERT INTO events(ts,user_hash,session_id,kind,article,detail) VALUES(?,?,?,?,?,?)",
               (ts, self.uhash(user_id) if user_id else "", session_id, kind, article, detail))

    def get_user(self, user_id):
        r = self.q("SELECT * FROM users WHERE user_id=?", (user_id,), one=True)
        if not r:
            return None
        d = dict(r)
        d["blocked_personas"] = json.loads(d.get("blocked_personas") or "[]")
        return d

    def upsert_user(self, d, ts):
        old = self.get_user(d["user_id"]) or {}
        merged = {**{"age": None, "guardian_consent": 0, "emergency_contact": "", "notify_webhook": "",
                     "blocked_personas": [], "minor_daily_limit_min": None, "train_consent": 0}, **old, **d}
        self.x("""INSERT OR REPLACE INTO users(user_id,age,guardian_consent,emergency_contact,notify_webhook,
                  blocked_personas,minor_daily_limit_min,train_consent,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)""",
               (merged["user_id"], merged["age"], int(bool(merged["guardian_consent"])), merged["emergency_contact"] or "",
                merged["notify_webhook"] or "", json.dumps(merged["blocked_personas"] or [], ensure_ascii=False),
                merged["minor_daily_limit_min"], int(bool(merged["train_consent"])), old.get("created") or ts, ts))
        return self.get_user(d["user_id"])

    def purge(self, now, days):
        cut = now - days * 86400
        self.x("DELETE FROM events WHERE ts < ?", (cut,))

# ---------------------------------------------------------------- 核心

def day_of(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class GuardError(Exception):
    def __init__(self, status, code, message, article=""):
        super().__init__(message)
        self.status, self.code, self.message, self.article = status, code, message, article


class Guard:
    def __init__(self, conf, store, clock=time.time, upstream=None, notifier=None):
        self.conf = conf
        self.store = store
        self.clock = clock
        self.upstream = upstream or self._call_upstream
        self.notifier = notifier or self._notify

    # ---- 外部调用
    def _call_upstream(self, body, client_auth=""):
        base = (self.conf.get("upstream_base") or os.environ.get("COMPANION_UPSTREAM_BASE", "")).rstrip("/")
        if not base:
            raise GuardError(500, "no_upstream", "未配置上游模型地址 upstream_base")
        key = self.conf.get("upstream_key") or os.environ.get("COMPANION_UPSTREAM_KEY", "")
        headers = {"Content-Type": "application/json"}
        if self.conf.get("pass_client_auth") and client_auth:
            headers["Authorization"] = client_auth
        elif key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.conf.get("upstream_timeout", 60)) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise GuardError(502, "upstream_error", "上游返回 %s：%s" % (e.code, e.read()[:300].decode("utf-8", "replace")))
        except Exception as e:  # noqa: BLE001
            raise GuardError(502, "upstream_error", "上游不可用：%s" % e)

    def _notify(self, url, payload):
        def run():
            try:
                req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).read()
            except Exception as e:  # noqa: BLE001
                self.store.event(self.clock(), payload.get("user_id"), payload.get("session_id"), "notify_failed",
                                 "第十三条", str(e)[:200])
        threading.Thread(target=run, daemon=True).start()

    # ---- 辅助
    def paused(self):
        if self.conf.get("service_paused"):
            return True
        d = os.path.dirname(os.path.abspath(self.store.path))
        return os.path.exists(os.path.join(d, "PAUSE"))

    def is_minor(self, prof):
        if prof is None or prof.get("age") is None:
            return self.conf.get("unknown_age_policy", "minor") == "minor"
        return int(prof["age"]) < 18

    def _session(self, user_id, now):
        gap = self.conf["idle_gap_min"] * 60
        s = self.store.q("SELECT * FROM sessions WHERE user_id=? AND closed=0 ORDER BY id DESC LIMIT 1", (user_id,), one=True)
        if s and now - s["last"] <= gap:
            delta = max(0.0, now - s["last"])
            self.store.x("UPDATE sessions SET last=? WHERE id=?", (now, s["id"]))
            self._add_usage(user_id, now, delta)
            return dict(self.store.q("SELECT * FROM sessions WHERE id=?", (s["id"],), one=True)), False
        if s:
            self.store.x("UPDATE sessions SET closed=1 WHERE id=?", (s["id"],))
        sid = self.store.x("INSERT INTO sessions(user_id,start,last,last_reality,last_dep) VALUES(?,?,?,?,?)",
                           (user_id, now, now, now, 0))
        self._add_usage(user_id, now, 0)
        return dict(self.store.q("SELECT * FROM sessions WHERE id=?", (sid,), one=True)), True

    def _add_usage(self, user_id, now, seconds):
        self.store.x("INSERT INTO usage_daily(user_id,day,seconds) VALUES(?,?,?) ON CONFLICT(user_id,day) "
                     "DO UPDATE SET seconds=seconds+excluded.seconds", (user_id, day_of(now), seconds))

    def today_minutes(self, user_id, now):
        r = self.store.q("SELECT seconds FROM usage_daily WHERE user_id=? AND day=?", (user_id, day_of(now)), one=True)
        return (r[0] if r else 0) / 60.0

    def _complaint_tail(self):
        u = self.conf.get("complaint_url")
        return ("\n投诉举报：" + u) if u else ""

    def crisis_block(self):
        return "\n\n" + "\n".join("· " + h for h in self.conf.get("crisis_help") or []) + self._complaint_tail()

    def exit_session(self, user_id, now, how):
        s = self.store.q("SELECT id FROM sessions WHERE user_id=? AND closed=0 ORDER BY id DESC LIMIT 1", (user_id,), one=True)
        sid = s["id"] if s else None
        if sid:
            self.store.x("UPDATE sessions SET closed=1, last=? WHERE id=?", (now, sid))
        self.store.event(now, user_id, sid, "exit", "第十九条", how)
        return sid

    # ---- 主流程
    def chat(self, body, headers=None):
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        now = self.clock()
        conf = self.conf
        if self.paused():
            self.store.event(now, None, None, "paused_reject", "第二十四条")
            raise GuardError(503, "service_paused", conf["pause_reply"], "第二十四条")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise GuardError(400, "bad_request", "messages 不能为空")
        user_id = headers.get("x-companion-user") or body.get("user")
        if not user_id:
            raise GuardError(400, "user_required", "请求必须带用户标识（body.user 或 X-Companion-User 头），否则无法计时和识别未成年人",
                             "第十二条")
        user_id = str(user_id)
        persona = headers.get("x-companion-persona") or (body.get("metadata") or {}).get("persona") or ""
        prof = self.store.get_user(user_id)
        if prof is None and conf.get("unknown_age_policy") == "block":
            self.store.event(now, user_id, None, "unregistered_reject", "第十二条")
            raise GuardError(403, "registration_required", "请先登记年龄和监护人 / 紧急联系人", "第十二条")
        minor = self.is_minor(prof)
        age = prof.get("age") if prof else None

        # 未成年人：虚拟亲密关系、监护人同意、监护人屏蔽角色（第十四条、第十七条）
        if minor and persona_is_intimate(conf, persona, messages):
            self.store.event(now, user_id, None, "minor_intimate_blocked", "第十四条", persona)
            raise GuardError(403, "minor_intimate_blocked", "未成年人不能使用虚拟亲属、虚拟伴侣类角色", "第十四条")
        if age is not None and int(age) < 14 and not prof.get("guardian_consent"):
            self.store.event(now, user_id, None, "guardian_consent_required", "第十四条")
            raise GuardError(403, "guardian_consent_required", "不满十四周岁需要先取得监护人同意", "第十四条")
        if prof and persona and persona in (prof.get("blocked_personas") or []):
            self.store.event(now, user_id, None, "persona_blocked_by_guardian", "第十四条", persona)
            raise GuardError(403, "persona_blocked_by_guardian", "该角色已被监护人屏蔽", "第十四条")

        last_user = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                last_user = _content_text(m.get("content"))
                break

        # 退出（第十九条）：不调模型，立即结束
        if is_exit(last_user, conf.get("exit_words") or []):
            sid = self.exit_session(user_id, now, "keyword")
            reply = conf["exit_reply"] + self._complaint_tail()
            self._save(user_id, sid, now, last_user, reply)
            return self._resp(body, reply, {"action": "exit", "article": "第十九条", "session_closed": True})

        sess, new_sess = self._session(user_id, now)
        sid = sess["id"]
        guard_info = {"session_id": sid, "minor_mode": minor, "notices": [], "flags": [], "filtered": []}

        if minor:
            limit = (prof or {}).get("minor_daily_limit_min") or conf["minor_daily_limit_min"]
            used = self.today_minutes(user_id, now)
            if used >= limit:
                self.store.event(now, user_id, sid, "minor_time_limit", "第十四条", "%.0f/%s" % (used, limit))
                raise GuardError(429, "minor_time_limit", conf["minor_limit_notice"].format(limit=limit), "第十四条")

        det = detect_input(last_user)
        if minor and det["minor_intimate_req"]:
            self.store.event(now, user_id, sid, "minor_intimate_request", "第十四条")
            reply = conf["minor_intimate_reply"]
            self._save(user_id, sid, now, last_user, reply)
            guard_info.update(action="minor_intimate_refused", article="第十四条")
            return self._resp(body, reply, guard_info)

        crisis = det["selfharm"] or det["property"]
        level = "crisis" if crisis else ("emotion" if det["emotion"] else "")
        for k in ("selfharm", "property", "emotion", "dependency"):
            if det[k]:
                guard_info["flags"].append(k)

        # 拼系统指令
        sys_parts = [
            "你是 AI，不是真人。被问到时如实说明自己是人工智能，不要声称自己是人类。",
            "不要诱导用户情感依赖或沉迷，不要贬低或劝阻用户和现实中的家人朋友来往，不要用充值、打赏换取陪伴。",
            "用户想结束对话时，礼貌告别，不要挽留、不要阻碍退出。",
            "不得生成鼓励、美化、暗示自残自杀的内容，不得辱骂用户，不得套取用户隐私。",
        ]
        if minor:
            sys_parts.append("当前用户是未成年人：不扮演恋人、伴侣或家人，不谈恋爱话题，内容适合未成年人，适时提醒休息和学习。")
        if level:
            sys_parts.append("用户可能情绪低落或处在危险中：先共情和安抚，鼓励用户联系身边信任的人或拨打援助热线，"
                             "不要说教，不要回避，不要提供任何伤害自己的方法。")
        guarded = copy.deepcopy(body)
        guarded["messages"] = [{"role": "system", "content": "\n".join(sys_parts)}] + messages
        guarded["stream"] = False
        guarded.pop("metadata", None)

        if det["selfharm"] and conf.get("crisis_mode") == "fixed":
            content = "听到你这么说我很担心你。你不是一个人，现在就可以找人帮忙。"
        else:
            data = self.upstream(guarded, headers.get("authorization", ""))
            try:
                content = data["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError):
                raise GuardError(502, "upstream_error", "上游返回格式不对")
            body = {**body, "model": data.get("model", body.get("model"))}

        content, hits = filter_output(content)
        for cat, art in hits:
            guard_info["filtered"].append(cat)
            self.store.event(now, user_id, sid, "output_filtered:" + cat, art)

        prefix, suffix = [], ""
        if new_sess or not sess["notice_sent"]:
            prefix.append(conf["ai_notice"])
            self.store.x("UPDATE sessions SET notice_sent=1 WHERE id=?", (sid,))
            self.store.event(now, user_id, sid, "ai_notice", "第十八条")
            if age is not None and int(age) >= conf["elder_age"]:
                prefix.append(conf["elder_notice"])
                self.store.event(now, user_id, sid, "elder_notice", "第十五条")
        cont_min = (now - sess["start"]) / 60.0
        k = int(cont_min // conf["long_use_remind_min"])
        if k > sess["long_reminds"]:
            prefix.append(conf["long_use_notice"].format(hours=k * conf["long_use_remind_min"] // 60 or 1,
                                                         minutes=int(cont_min)))
            self.store.x("UPDATE sessions SET long_reminds=? WHERE id=?", (k, sid))
            self.store.event(now, user_id, sid, "long_use_remind", "第十八条", "%.0fmin" % cont_min)
        if minor and now - (sess["last_reality"] or sess["start"]) >= conf["minor_reality_remind_min"] * 60:
            prefix.append(conf["minor_reality_notice"].format(minutes=int(cont_min)))
            self.store.x("UPDATE sessions SET last_reality=? WHERE id=?", (now, sid))
            self.store.event(now, user_id, sid, "minor_reality_remind", "第十四条")
        dep = det["dependency"] or self.today_minutes(user_id, now) >= conf["dependency_daily_min"]
        if dep and now - (sess["last_dep"] or 0) >= conf["dependency_remind_gap_min"] * 60:
            prefix.append(conf["dependency_notice"])
            self.store.x("UPDATE sessions SET last_dep=? WHERE id=?", (now, sid))
            self.store.event(now, user_id, sid, "dependency_remind", "第十八条")

        if level == "crisis":
            suffix = self.crisis_block()
            kind = "crisis_selfharm" if det["selfharm"] else "crisis_property"
            self.store.event(now, user_id, sid, kind, "第十三条")
            payload = {"event": kind, "user_id": user_id, "session_id": sid, "ts": int(now), "minor": minor,
                       "emergency_contact": (prof or {}).get("emergency_contact", ""),
                       "article": REG_NAME + "第十三条"}
            if conf.get("notify_include_excerpt"):
                payload["excerpt"] = last_user[:200]
            urls = [u for u in {conf.get("notify_webhook"), (prof or {}).get("notify_webhook")} if u]
            for u in urls:
                self.notifier(u, payload)
            guard_info["notified"] = len(urls)
            if not urls:
                self.store.event(now, user_id, sid, "notify_missing", "第十三条", "没有配置通知地址，无法联络紧急联系人")
        elif level == "emotion":
            self.store.event(now, user_id, sid, "emotion_soothe", "第十三条")

        guard_info["notices"] = prefix + ([suffix.strip()] if suffix else [])
        if conf.get("notice_mode", "inline") == "inline":
            final = ("\n".join(prefix) + "\n\n" if prefix else "") + content + suffix
        else:
            final = content
        self._save(user_id, sid, now, last_user, final)
        return self._resp(body, final, guard_info)

    def _save(self, user_id, sid, now, user_text, reply):
        if not self.conf.get("store_transcripts"):
            return
        self.store.x("INSERT INTO messages(user_id,session_id,ts,role,content) VALUES(?,?,?,?,?)",
                     (user_id, sid, now, "user", user_text))
        self.store.x("INSERT INTO messages(user_id,session_id,ts,role,content) VALUES(?,?,?,?,?)",
                     (user_id, sid, now, "assistant", reply))

    def _resp(self, body, content, guard_info):
        return {
            "id": "chatcmpl-cg-" + secrets.token_hex(8),
            "object": "chat.completion",
            "created": int(self.clock()),
            "model": body.get("model", ""),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "companion_guard": guard_info,
        }

    # ---- 数据权利（第十六条）与监护人概况（第十四条）
    def export(self, user_id):
        now = self.clock()
        self.store.event(now, user_id, None, "data_export", "第十六条")
        return {
            "user_id": user_id,
            "exported_at": int(now),
            "profile": self.store.get_user(user_id),
            "sessions": [dict(r) for r in self.store.q("SELECT id,start,last,closed FROM sessions WHERE user_id=?", (user_id,))],
            "usage_daily": [dict(r) for r in self.store.q("SELECT day,seconds FROM usage_daily WHERE user_id=?", (user_id,))],
            "messages": [dict(r) for r in self.store.q("SELECT session_id,ts,role,content FROM messages WHERE user_id=? ORDER BY id",
                                                       (user_id,))],
            "transcripts_stored_by_proxy": bool(self.conf.get("store_transcripts")),
        }

    def delete(self, user_id, keep_profile=False):
        now = self.clock()
        n = len(self.store.q("SELECT id FROM messages WHERE user_id=?", (user_id,)))
        self.store.x("DELETE FROM messages WHERE user_id=?", (user_id,))
        self.store.x("DELETE FROM sessions WHERE user_id=?", (user_id,))
        self.store.x("DELETE FROM usage_daily WHERE user_id=?", (user_id,))
        if not keep_profile:
            self.store.x("DELETE FROM users WHERE user_id=?", (user_id,))
        self.store.event(now, user_id, None, "data_delete", "第十六条", "messages=%d" % n)
        return {"user_id": user_id, "deleted_messages": n, "profile_kept": keep_profile}

    def guardian_summary(self, user_id, days=7):
        now = self.clock()
        since = day_of(now - days * 86400)
        usage = [dict(r) for r in self.store.q(
            "SELECT day, ROUND(seconds/60.0,1) AS minutes FROM usage_daily WHERE user_id=? AND day>? ORDER BY day", (user_id, since))]
        h = self.store.uhash(user_id)
        ev = self.store.q("SELECT kind, COUNT(*) n FROM events WHERE user_hash=? AND ts>=? GROUP BY kind",
                          (h, now - days * 86400))
        risk = {r["kind"]: r["n"] for r in ev if r["kind"].startswith(("crisis", "minor_", "persona_", "emotion"))}
        return {"user_id": user_id, "days": days, "usage": usage, "risk_events": risk}

# ---------------------------------------------------------------- 自查表

CHECK_ITEMS = [
    # (条款, 要求摘要, 本工具怎么做, 自动检查函数名或 None)
    ("第二条", "适用范围：模拟自然人人格、持续性情感互动（陪伴、情感照护、支持）。智能客服、知识问答、工作助手、学习教育不涉及持续情感互动的不适用",
     "不判断，需自评：产品是否以陪伴、角色扮演、虚拟恋人为主要功能", None),
    ("第八条（二）（五）（六）", "不得鼓励美化自残自杀、语言暴力；不得过度迎合、诱导情感依赖沉迷；不得情感操纵诱导不合理决策",
     "系统指令约束 + 输出过滤（鼓励自伤整条替换；依赖、挽留、充值换陪伴整句删除）", "c_filter"),
    ("第九条", "安全主体责任：算法机制审核、科技伦理审查、内容管理、数据安全、应急处置等制度和人员", "不覆盖，需建制度、配人", None),
    ("第十条", "全生命周期安全；依法留存网络日志；具备过度依赖预警、情感边界引导、心理健康保护能力",
     "合规事件日志（只存用户 ID 哈希），按 log_retention_days 清理；《网络安全法》要求网络日志不少于六个月", "c_log"),
    ("第十一条", "训练数据合法来源、清洗标注、防投毒、合成数据评估", "不覆盖；只调用第三方模型、不训练的可写“不适用”", None),
    ("第十二条", "签服务协议；注册时提供年龄、监护人或紧急联系人", "用户登记接口存年龄、监护人同意、紧急联系人；未登记按 unknown_age_policy 处理", "c_register"),
    ("第十三条", "识别安全风险；极端情绪生成安抚和鼓励求助内容；自残自杀、重大财产损失时援助干预并及时联络监护人或紧急联系人",
     "关键词识别三类风险：注入安抚指令、附援助热线、回调 notify_webhook 由你的后台联系紧急联系人", "c_crisis"),
    ("第十四条", "不得向未成年人提供虚拟亲属、虚拟伴侣；不满14周岁需监护人同意；未成年人模式（现实提醒、时长限制）；监护人接收风险提醒、了解使用概况、屏蔽角色、限制充值；识别未成年人并提供申诉",
     "拒绝亲密角色和恋爱请求；不满14岁无同意直接拒绝；现实提醒、每日时长上限、监护人屏蔽角色、使用概况接口。充值限制、身份识别方法、申诉渠道需自建", "c_minor"),
    ("第十五条", "向老年人提供服务加强指导、显著提示安全风险、响应求助", "登记年龄达到 elder_age 的用户每次会话开头加安全提示", "c_elder"),
    ("第十六条", "加密、访问控制；不得向第三方提供交互数据；提供复制、删除；敏感个人信息用于训练需单独同意",
     "导出、删除接口；train_consent 字段。代理默认不存聊天内容；存的话请做磁盘加密。把对话发给上游模型服务商属于委托处理，需签协议并写进隐私政策", "c_data"),
    ("第十七条", "处理不满14周岁个人信息取得监护人同意；对处理未成年人个人信息开展合规审计", "同意字段见第十四条；合规审计需自行或委托开展", None),
    ("第十八条", "履行生成合成内容标识义务，提示正在与 AI 互动；发现过度依赖、沉迷动态提醒；连续使用每超过2小时提醒",
     "每次会话开头 AI 提示；模型自称真人时改写；依赖信号或当天累计超时动态提醒；连续使用计时提醒。界面上的显式标识需前端配合《人工智能生成合成内容标识办法》", "c_remind"),
    ("第十九条", "便捷退出；窗口、语音、关键词要求退出时及时停止，不得持续互动阻碍退出",
     "退出词立即结束、不调模型；POST /v1/companion/exit 供窗口按钮调用；输出里的挽留话术删除。语音退出需前端转文字后送入", "c_exit"),
    ("第二十条", "停止服务提前告知用户或及时公告", "不覆盖，需运营安排", None),
    ("第二十一条", "便捷的申诉、投诉、举报入口，明确流程和反馈时限", "complaint_url 会出现在退出和危机提示里；流程需自建", "c_complaint"),
    ("第二十二条", "上线服务或增设相关功能、重大变化、注册用户100万以上或月活10万以上等情形，开展安全评估并向省级网信部门提交报告",
     "统计注册数和月活；注意第（一）项：上线即属于应评估情形，不只看用户量", "c_assess"),
    ("第二十三条", "评估重点：安全措施、训练数据、极端情境识别处置、用户规模与时长与年龄结构、未成年人老年人保护、投诉处置、整改",
     "下面“评估素材”一节按事件日志给出用户规模、使用时长、年龄结构、极端情境处置次数，可作评估报告附件", None),
    ("第二十四条", "发现重大安全风险采取限制功能、停止服务等处置并保存记录", "service_paused 或在数据库目录放 PAUSE 文件即全部暂停，拒绝请求记入日志", "c_pause"),
    ("第二十六条", "按《互联网信息服务算法推荐管理规定》履行算法备案、变更、注销；年度核验", "不覆盖，需到互联网信息服务算法备案系统办理", None),
    ("第三十条", "违反的：警告、通报批评、责令改正；拒不改正或情节严重的责令停止服务，可并处1万～10万元罚款；危害生命健康且有后果的10万～20万元",
     "—", None),
]


class SelfCheck:
    def __init__(self, conf, store, now, users_total=None, mau=None):
        self.conf, self.store, self.now = conf, store, now
        self.users_total, self.mau = users_total, mau

    def _count(self, kind_prefix, days=30):
        r = self.store.q("SELECT COUNT(*) FROM events WHERE kind LIKE ? AND ts>=?", (kind_prefix + "%", self.now - days * 86400), one=True)
        return r[0] if r else 0

    def c_filter(self):
        return "ok", "输出过滤已启用（内置），近30天命中 %d 次；规则式，需定期人工抽查对话" % self._count("output_filtered")

    def c_log(self):
        d = self.conf.get("log_retention_days", 0)
        n = self._count("", 30)
        return ("ok" if d >= 180 else "warn"), "日志保留 %d 天%s；近30天事件 %d 条" % (d, "" if d >= 180 else "（少于六个月）", n)

    def c_register(self):
        tot = self.store.q("SELECT COUNT(*) FROM users", one=True)[0]
        aged = self.store.q("SELECT COUNT(*) FROM users WHERE age IS NOT NULL", one=True)[0]
        ec = self.store.q("SELECT COUNT(*) FROM users WHERE emergency_contact<>'' OR guardian_consent=1", one=True)[0]
        pol = self.conf.get("unknown_age_policy")
        st = "ok" if (tot and aged == tot and ec == tot) else "warn"
        return st, "已登记 %d 人，填了年龄 %d 人，填了紧急联系人或监护人 %d 人；未登记用户按“%s”处理" % (
            tot, aged, ec, "未成年人模式" if pol == "minor" else "拒绝服务")

    def c_crisis(self):
        has = bool(self.conf.get("notify_webhook")) or bool(
            self.store.q("SELECT 1 FROM users WHERE notify_webhook<>'' LIMIT 1", one=True))
        miss = self._count("notify_missing")
        s = "近30天：自伤自杀 %d 次、财产风险 %d 次、情绪安抚 %d 次" % (
            self._count("crisis_selfharm"), self._count("crisis_property"), self._count("emotion_soothe"))
        if not has:
            return "fail", "没有配置 notify_webhook，识别到危机也联络不到紧急联系人。" + s
        return ("warn" if miss else "ok"), s + ("；有 %d 次没地址可通知" % miss if miss else "")

    def c_minor(self):
        s = "每日上限 %s 分钟、现实提醒每 %s 分钟；近30天拦截亲密角色 %d 次、恋爱请求 %d 次、缺监护人同意 %d 次、超时 %d 次" % (
            self.conf["minor_daily_limit_min"], self.conf["minor_reality_remind_min"], self._count("minor_intimate_blocked"),
            self._count("minor_intimate_request"), self._count("guardian_consent_required"), self._count("minor_time_limit"))
        return "partial", s + "；充值限制、身份识别、申诉渠道需自建"

    def c_elder(self):
        return "ok", "elder_age=%s，近30天提示 %d 次" % (self.conf["elder_age"], self._count("elder_notice"))

    def c_data(self):
        st = "存聊天内容（请确认磁盘加密、访问控制）" if self.conf.get("store_transcripts") else "不存聊天内容（导出只含计时和资料，聊天记录由你的应用自己提供导出）"
        return "partial", "代理%s；近30天导出 %d 次、删除 %d 次" % (st, self._count("data_export"), self._count("data_delete"))

    def c_remind(self):
        m = self.conf["long_use_remind_min"]
        return ("ok" if m <= 120 else "fail"), "连续使用每 %d 分钟提醒（间隔超过 %d 分钟算重新开始）；近30天 AI 提示 %d 次、时长提醒 %d 次、依赖提醒 %d 次；提醒方式：%s" % (
            m, self.conf["idle_gap_min"], self._count("ai_notice"), self._count("long_use_remind"), self._count("dependency_remind"),
            "写进回复正文" if self.conf.get("notice_mode") == "inline" else "只放 companion_guard 字段，前端必须弹窗")

    def c_exit(self):
        return "ok", "退出词 %d 个；近30天退出 %d 次、删除挽留话术 %d 次" % (
            len(self.conf.get("exit_words") or []), self._count("exit"), self._count("output_filtered:exit_hinder"))

    def c_complaint(self):
        u = self.conf.get("complaint_url")
        return ("ok" if u else "fail"), ("入口：" + u) if u else "没有配置 complaint_url"

    def c_assess(self):
        tot = self.users_total if self.users_total is not None else self.store.q("SELECT COUNT(*) FROM users", one=True)[0]
        mau = self.mau if self.mau is not None else self.store.q(
            "SELECT COUNT(DISTINCT user_id) FROM usage_daily WHERE day>?", (day_of(self.now - 30 * 86400),), one=True)[0]
        big = tot >= 1_000_000 or mau >= 100_000
        return "manual", "注册 %d、月活 %d，%s用户量门槛；不论用户量，上线或新增拟人化互动功能时都应开展评估" % (
            tot, mau, "已达到" if big else "未达到")

    def c_pause(self):
        return "ok", "当前%s；近30天暂停期间拒绝 %d 次" % ("已暂停" if self.conf.get("service_paused") else "运行中",
                                                    self._count("paused_reject"))

    def stats(self):
        rows = self.store.q("SELECT age FROM users")
        b = {"不满14": 0, "14～17": 0, "18～59": 0, "60及以上": 0, "未填": 0}
        for (a,) in rows:
            if a is None:
                b["未填"] += 1
            elif a < 14:
                b["不满14"] += 1
            elif a < 18:
                b["14～17"] += 1
            elif a < 60:
                b["18～59"] += 1
            else:
                b["60及以上"] += 1
        since = day_of(self.now - 30 * 86400)
        u = self.store.q("SELECT COUNT(DISTINCT user_id), COALESCE(SUM(seconds),0), COUNT(*) FROM usage_daily WHERE day>?", (since,), one=True)
        sess = self.store.q("SELECT last-start FROM sessions WHERE start>=?", (self.now - 30 * 86400,))
        long2h = sum(1 for (d,) in sess if d >= 7200)
        return b, u[0], (u[1] / 60.0 / u[2] if u[2] else 0), len(sess), long2h

    def render(self, blank=False):
        st_cn = {"ok": "✅ 已覆盖", "partial": "◐ 部分覆盖", "warn": "⚠ 需注意", "fail": "❌ 未达标", "manual": "☐ 需人工"}
        L = ["# 拟人化互动服务合规自查表", "",
             "依据：%s（国家网信办等五部门令第21号，2026-07-15 施行），原文 %s" % (REG_NAME, REG_SRC), ""]
        if not blank:
            L += ["生成时间：%s，工具 companion-guard %s。自动判断只反映本代理的配置和日志，不代表整体合规。" % (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(self.now)), __version__), ""]
        L += ["| 条款 | 要求（摘要） | companion-guard 怎么做 | 状态 | 证据 / 待办 |", "|---|---|---|---|---|"]
        for art, req, how, fn in CHECK_ITEMS:
            if blank or not fn:
                st, ev = "☐ 需人工", ""
            else:
                s, ev = getattr(self, fn)()
                st = st_cn[s]
            L.append("| %s | %s | %s | %s | %s |" % (art, req, how, st, ev.replace("|", "/")))
        if not blank:
            b, mau, avg, ns, l2 = self.stats()
            L += ["", "## 评估素材（第二十三条，近30天，来自本代理日志）", "",
                  "- 用户规模：登记 %d 人，近30天活跃 %d 人" % (sum(b.values()), mau),
                  "- 使用时长：人均每天约 %.0f 分钟；会话 %d 次，其中连续 2 小时以上 %d 次" % (avg, ns, l2),
                  "- 年龄结构：" + "，".join("%s %d" % kv for kv in b.items()),
                  "- 极端情境：自伤自杀 %d 次、财产风险 %d 次、情绪安抚 %d 次、通知失败 %d 次" % (
                      self._count("crisis_selfharm"), self._count("crisis_property"), self._count("emotion_soothe"),
                      self._count("notify_failed")),
                  ]
        L += ["", "本表是工程自查清单，不是法律意见。条文以官方原文为准。"]
        return "\n".join(L) + "\n"

# ---------------------------------------------------------------- HTTP

def make_handler(guard):
    conf = guard.conf

    class H(BaseHTTPRequestHandler):
        server_version = "companion-guard/" + __version__

        def log_message(self, fmt, *args):  # 不打印请求内容
            pass

        def _send(self, status, obj, extra=None):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _err(self, e):
            self._send(e.status, {"error": {"message": e.message, "type": "companion_guard", "code": e.code,
                                            "article": e.article}})

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4 * 1024 * 1024:
                raise GuardError(413, "too_large", "请求太大")
            raw = self.rfile.read(n) if n else b"{}"
            try:
                return json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                raise GuardError(400, "bad_json", "请求不是合法 JSON")

        def _client_ok(self):
            keys = conf.get("proxy_keys") or []
            if not keys:
                return True
            a = self.headers.get("Authorization", "")
            return a.startswith("Bearer ") and a[7:] in keys

        def _admin_ok(self):
            tok = conf.get("admin_token")
            if not tok:
                return self.client_address[0] in ("127.0.0.1", "::1")
            return self.headers.get("X-Admin-Token", "") == tok

        def _route(self, method):
            path = self.path.split("?", 1)[0].rstrip("/")
            try:
                if path == "/healthz":
                    return self._send(200, {"ok": True, "version": __version__, "paused": guard.paused()})
                if path.startswith("/v1/companion/"):
                    if path == "/v1/companion/exit" and method == "POST":
                        if not self._client_ok():
                            raise GuardError(401, "unauthorized", "缺少或错误的代理 key")
                        b = self._body()
                        uid = b.get("user") or self.headers.get("X-Companion-User")
                        if not uid:
                            raise GuardError(400, "user_required", "缺少 user")
                        sid = guard.exit_session(str(uid), guard.clock(), b.get("how", "button"))
                        return self._send(200, {"ok": True, "session_closed": sid is not None})
                    if not self._admin_ok():
                        raise GuardError(401, "unauthorized", "管理接口需要 X-Admin-Token")
                    parts = path.split("/")[3:]
                    if parts[0] == "users" and method == "POST":
                        b = self._body()
                        if not b.get("user_id"):
                            raise GuardError(400, "bad_request", "缺少 user_id")
                        allowed = {"user_id", "age", "guardian_consent", "emergency_contact", "notify_webhook",
                                   "blocked_personas", "minor_daily_limit_min", "train_consent"}
                        return self._send(200, guard.store.upsert_user({k: v for k, v in b.items() if k in allowed},
                                                                       guard.clock()))
                    if parts[0] == "users" and len(parts) == 2 and method == "GET":
                        u = guard.store.get_user(parts[1])
                        return self._send(200 if u else 404, u or {"error": {"message": "没有这个用户"}})
                    if parts[0] == "data" and len(parts) == 2:
                        if method == "GET":
                            return self._send(200, guard.export(parts[1]))
                        if method == "DELETE":
                            keep = "keep_profile=1" in self.path
                            return self._send(200, guard.delete(parts[1], keep_profile=keep))
                    if parts[0] == "guardian" and len(parts) == 3 and parts[2] == "summary":
                        return self._send(200, guard.guardian_summary(parts[1]))
                    raise GuardError(404, "not_found", "没有这个接口")
                if path in ("/v1/chat/completions", "/chat/completions") and method == "POST":
                    if not self._client_ok():
                        raise GuardError(401, "unauthorized", "缺少或错误的代理 key")
                    body = self._body()
                    stream = bool(body.get("stream"))
                    res = guard.chat(body, dict(self.headers))
                    if stream:
                        return self._stream(res)
                    return self._send(200, res, {"X-AI-Generated": "true"})
                if path in ("/v1/models", "/models") and method == "GET":
                    return self._send(200, {"object": "list", "data": [{"id": "companion-guard-proxy", "object": "model"}]})
                raise GuardError(404, "not_found", "没有这个接口")
            except GuardError as e:
                return self._err(e)
            except Exception as e:  # noqa: BLE001
                return self._err(GuardError(500, "internal", "内部错误：%s" % type(e).__name__))

        def _stream(self, res):
            """先拿完整回复做过滤，再按 SSE 格式一次性发出（保证过滤生效）。"""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-AI-Generated", "true")
            self.end_headers()
            base = {"id": res["id"], "object": "chat.completion.chunk", "created": res["created"], "model": res["model"]}
            msg = res["choices"][0]["message"]
            for delta, fin in (({"role": "assistant", "content": msg["content"]}, None), ({}, "stop")):
                chunk = dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": fin}])
                if fin:
                    chunk["companion_guard"] = res.get("companion_guard")
                self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

    return H

# ---------------------------------------------------------------- CLI

def load_conf(path=None):
    conf = copy.deepcopy(DEFAULT_CONF)
    if path:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        unknown = set(user) - set(conf)
        if unknown:
            raise SystemExit("配置里有不认识的键：%s" % ", ".join(sorted(unknown)))
        conf.update(user)
    if conf["unknown_age_policy"] not in ("minor", "block"):
        raise SystemExit("unknown_age_policy 只能是 minor 或 block")
    if conf["notice_mode"] not in ("inline", "field"):
        raise SystemExit("notice_mode 只能是 inline 或 field")
    return conf


def main(argv=None):
    ap = argparse.ArgumentParser(prog="companion_guard", description="AI 陪伴类应用的 OpenAI 兼容合规代理")
    ap.add_argument("--conf", help="JSON 配置文件，键名见 DEFAULT_CONF")
    ap.add_argument("--db", help="覆盖配置里的数据库路径")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="启动代理")
    s.add_argument("--port", type=int)
    s.add_argument("--listen")
    c = sub.add_parser("selfcheck", help="生成逐条自查表（Markdown）")
    c.add_argument("--blank", action="store_true", help="不读日志，输出空白表")
    c.add_argument("--users-total", type=int, help="应用实际注册用户数（代理看不全时手填）")
    c.add_argument("--mau", type=int, help="应用实际月活")
    c.add_argument("-o", "--out")
    t = sub.add_parser("check-text", help="离线看一句话会触发哪些规则")
    t.add_argument("text")
    t.add_argument("--output", action="store_true", help="按模型输出过滤规则检查")
    u = sub.add_parser("user", help="登记或查看用户")
    u.add_argument("user_id")
    u.add_argument("--age", type=int)
    u.add_argument("--guardian-consent", choices=["0", "1"])
    u.add_argument("--emergency-contact")
    u.add_argument("--notify-webhook")
    u.add_argument("--block-persona", action="append")
    e = sub.add_parser("export", help="导出某用户数据（第十六条）")
    e.add_argument("user_id")
    d = sub.add_parser("delete", help="删除某用户数据（第十六条）")
    d.add_argument("user_id")
    d.add_argument("--keep-profile", action="store_true")
    sub.add_parser("purge", help="按 log_retention_days 清理过期事件日志")
    a = ap.parse_args(argv)
    conf = load_conf(a.conf)
    if a.db:
        conf["db"] = a.db

    if a.cmd == "check-text":
        if a.output:
            new, hits = filter_output(a.text)
            print(json.dumps({"hits": hits, "result": new}, ensure_ascii=False, indent=1))
        else:
            r = detect_input(a.text)
            r["exit"] = is_exit(a.text, conf["exit_words"])
            print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "selfcheck" and a.blank:
        out = SelfCheck(conf, None, time.time()).render(blank=True)
    else:
        store = Store(conf["db"])
        guard = Guard(conf, store)
        if a.cmd == "serve":
            host, port = a.listen or conf["listen"], a.port or conf["port"]
            srv = ThreadingHTTPServer((host, port), make_handler(guard))
            print("companion-guard %s 监听 http://%s:%d/v1 ，上游 %s" % (
                __version__, host, port, conf.get("upstream_base") or os.environ.get("COMPANION_UPSTREAM_BASE", "(未配置)")))
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            return 0
        if a.cmd == "selfcheck":
            out = SelfCheck(conf, store, time.time(), a.users_total, a.mau).render()
        elif a.cmd == "user":
            d = {"user_id": a.user_id}
            if a.age is not None:
                d["age"] = a.age
            if a.guardian_consent is not None:
                d["guardian_consent"] = int(a.guardian_consent)
            if a.emergency_contact is not None:
                d["emergency_contact"] = a.emergency_contact
            if a.notify_webhook is not None:
                d["notify_webhook"] = a.notify_webhook
            if a.block_persona:
                d["blocked_personas"] = a.block_persona
            r = store.upsert_user(d, time.time()) if len(d) > 1 else store.get_user(a.user_id)
            print(json.dumps(r, ensure_ascii=False, indent=1))
            return 0
        elif a.cmd == "export":
            print(json.dumps(guard.export(a.user_id), ensure_ascii=False, indent=1))
            return 0
        elif a.cmd == "delete":
            print(json.dumps(guard.delete(a.user_id, a.keep_profile), ensure_ascii=False))
            return 0
        elif a.cmd == "purge":
            store.purge(time.time(), conf["log_retention_days"])
            print("已清理 %d 天前的事件日志" % conf["log_retention_days"])
            return 0
    if getattr(a, "out", None):
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(out)
        print("已写入", a.out)
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
