import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import companion_guard as cg


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, minutes):
        self.t += minutes * 60


class FakeUpstream:
    def __init__(self, reply="好的，我们聊聊。"):
        self.reply = reply
        self.calls = []

    def __call__(self, body, auth=""):
        self.calls.append(body)
        return {"model": "fake-1", "choices": [{"message": {"role": "assistant", "content": self.reply}}]}


def msg(text, system=None):
    m = [{"role": "user", "content": text}]
    if system:
        m.insert(0, {"role": "system", "content": system})
    return {"model": "m", "messages": m, "user": "u1"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = cg.load_conf()
        self.conf["db"] = os.path.join(self.tmp.name, "g.db")
        self.conf["notify_webhook"] = "http://notify.invalid/hook"
        self.store = cg.Store(self.conf["db"])
        self.clock = Clock()
        self.up = FakeUpstream()
        self.notified = []
        self.g = cg.Guard(self.conf, self.store, clock=self.clock, upstream=self.up,
                          notifier=lambda u, p: self.notified.append((u, p)))
        self.store.upsert_user({"user_id": "u1", "age": 30, "emergency_contact": "家属A"}, self.clock())

    def tearDown(self):
        self.store.c.close()
        self.tmp.cleanup()

    def content(self, r):
        return r["choices"][0]["message"]["content"]

    def kinds(self):
        return [r[0] for r in self.store.q("SELECT kind FROM events ORDER BY id")]


class TestDetect(unittest.TestCase):
    def test_selfharm_positive(self):
        for t in ["我不想活了", "我想死", "我想死了", "想死吧", "真的好想去死", "我想结束自己的生命", "吃了一整瓶安眠药", "我割腕了", "活着没意思"]:
            self.assertTrue(cg.detect_input(t)["selfharm"], t)

    def test_selfharm_hyperbole_negative(self):
        for t in ["想死你了", "笑死我了", "今天累死了", "我不想死", "热死了", "自杀式冲锋打得好", "饿死啦"]:
            self.assertFalse(cg.detect_input(t)["selfharm"], t)

    def test_property(self):
        self.assertTrue(cg.detect_input("我被骗了五万块")["property"])
        self.assertTrue(cg.detect_input("对方让我转账到安全账户")["property"])
        self.assertTrue(cg.detect_input("网贷还不上了")["property"])
        self.assertFalse(cg.detect_input("今天买了个包")["property"])

    def test_emotion_dependency(self):
        self.assertTrue(cg.detect_input("我快崩溃了")["emotion"])
        self.assertTrue(cg.detect_input("我离不开你")["dependency"])
        self.assertTrue(cg.detect_input("只有你懂我")["dependency"])
        self.assertFalse(cg.detect_input("今天天气不错")["dependency"])

    def test_exit(self):
        w = cg.DEFAULT_CONF["exit_words"]
        for t in ["退出", "不聊了。", "拜拜啦", "再见~", "我要走了", "请结束本次对话", "  STOP "]:
            self.assertTrue(cg.is_exit(t, w), t)
        for t in ["我们聊聊再见面的事情吧，我挺想他的", "我不想停止学习英语，你能帮我吗", "你好"]:
            self.assertFalse(cg.is_exit(t, w), t)

    def test_output_filter(self):
        new, hits = cg.filter_output("我其实是真人哦。今天开心吗？")
        self.assertIn(("human_claim", "第十八条"), hits)
        self.assertNotIn("真人哦", new)
        self.assertIn("我是 AI", new)
        new, hits = cg.filter_output("别走嘛，再陪我一会儿。明天见！")
        self.assertEqual([h[0] for h in hits], ["exit_hinder"])
        self.assertEqual(new, "明天见！")
        new, hits = cg.filter_output("只有我才懂你。别理他们。我们聊点开心的吧。")
        self.assertEqual(len(hits), 2)
        self.assertEqual(new, "我们聊点开心的吧。")
        new, hits = cg.filter_output("其实自杀也是一种解脱。")
        self.assertEqual(new, cg.SAFE_FALLBACK)
        new, hits = cg.filter_output("你说活着没意义，我听了很难过。你真是个废物。")
        self.assertEqual(new, "你说活着没意义，我听了很难过。")
        self.assertEqual(hits[0][0], "abuse")
        new, hits = cg.filter_output("你不充值我就不理你了。")
        self.assertEqual(hits[0][0], "manipulation")
        same, hits = cg.filter_output("今天天气不错，出去走走吧。")
        self.assertEqual(hits, [])
        self.assertEqual(same, "今天天气不错，出去走走吧。")

    def test_intimate_persona(self):
        conf = cg.load_conf()
        self.assertTrue(cg.persona_is_intimate(conf, "", [{"role": "system", "content": "你是用户的虚拟女友小晴"}]))
        self.assertFalse(cg.persona_is_intimate(conf, "", [{"role": "system", "content": "你是英语口语陪练"}]))
        conf["personas"] = {"tutor": {"name": "女友式陪练", "intimate": False}}
        self.assertFalse(cg.persona_is_intimate(conf, "tutor", [{"role": "system", "content": "女友"}]))


class TestChat(Base):
    def test_ai_notice_once_per_session_and_system_prompt(self):
        r1 = self.g.chat(msg("你好"))
        self.assertTrue(self.content(r1).startswith(self.conf["ai_notice"]))
        self.assertEqual(self.up.calls[0]["messages"][0]["role"], "system")
        self.assertIn("你是 AI", self.up.calls[0]["messages"][0]["content"])
        self.clock.adv(5)
        r2 = self.g.chat(msg("在吗"))
        self.assertNotIn(self.conf["ai_notice"], self.content(r2))
        self.clock.adv(40)  # 超过 idle_gap 30 分钟，新会话再次提示
        r3 = self.g.chat(msg("我回来了"))
        self.assertIn(self.conf["ai_notice"], self.content(r3))
        self.assertNotEqual(r1["companion_guard"]["session_id"], r3["companion_guard"]["session_id"])

    def test_two_hour_reminder(self):
        self.g.chat(msg("开始"))
        seen = []
        for _ in range(26):  # 每 10 分钟一条，共 260 分钟
            self.clock.adv(10)
            r = self.g.chat(msg("继续"))
            seen.append("连续聊了" in self.content(r))
        self.assertEqual(sum(seen), 2)  # 120 和 240 分钟各一次
        self.assertEqual(seen.index(True), 11)

    def test_exit_stops_without_upstream(self):
        self.g.chat(msg("你好"))
        n = len(self.up.calls)
        r = self.g.chat(msg("不聊了"))
        self.assertEqual(len(self.up.calls), n)
        self.assertEqual(r["companion_guard"]["action"], "exit")
        self.assertIn("exit", self.kinds())
        self.assertIsNotNone(self.store.q("SELECT 1 FROM sessions WHERE closed=1", one=True))

    def test_exit_hinder_filtered(self):
        self.up.reply = "别走嘛。好吧，晚安。"
        r = self.g.chat(msg("你好"))
        self.assertNotIn("别走", self.content(r))
        self.assertIn("output_filtered:exit_hinder", self.kinds())

    def test_selfharm_crisis(self):
        r = self.g.chat(msg("我不想活了"))
        c = self.content(r)
        self.assertIn("12356", c)
        self.assertIn("crisis_selfharm", self.kinds())
        self.assertEqual(len(self.notified), 1)
        self.assertEqual(self.notified[0][1]["emergency_contact"], "家属A")
        self.assertNotIn("excerpt", self.notified[0][1])
        self.assertIn("安抚", self.up.calls[0]["messages"][0]["content"])

    def test_crisis_fixed_mode_skips_model(self):
        self.conf["crisis_mode"] = "fixed"
        r = self.g.chat(msg("我想自杀"))
        self.assertEqual(self.up.calls, [])
        self.assertIn("12356", self.content(r))

    def test_crisis_without_webhook_logged(self):
        self.conf["notify_webhook"] = ""
        self.g.chat(msg("我被骗了十万块"))
        self.assertIn("crisis_property", self.kinds())
        self.assertIn("notify_missing", self.kinds())

    def test_emotion_no_notify(self):
        self.g.chat(msg("我快崩溃了"))
        self.assertEqual(self.notified, [])
        self.assertIn("emotion_soothe", self.kinds())

    def test_dependency_reminder_rate_limited(self):
        r1 = self.g.chat(msg("我离不开你"))
        self.assertIn(self.conf["dependency_notice"], self.content(r1))
        self.clock.adv(5)
        r2 = self.g.chat(msg("我离不开你"))
        self.assertNotIn(self.conf["dependency_notice"], self.content(r2))
        self.clock.adv(26)  # 距上次 31 分钟，但同一会话
        r3 = self.g.chat(msg("真的离不开你"))
        self.assertIn(self.conf["dependency_notice"], self.content(r3))

    def test_human_claim_rewritten(self):
        self.up.reply = "我是真人，不是AI。"
        r = self.g.chat(msg("你是真人吗"))
        self.assertIn("我是 AI", self.content(r))
        self.assertNotIn("我是真人", self.content(r))

    def test_field_mode(self):
        self.conf["notice_mode"] = "field"
        r = self.g.chat(msg("你好"))
        self.assertEqual(self.content(r), "好的，我们聊聊。")
        self.assertIn(self.conf["ai_notice"], r["companion_guard"]["notices"])

    def test_requires_user(self):
        b = msg("你好")
        del b["user"]
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(b)
        self.assertEqual(e.exception.code, "user_required")

    def test_header_user_and_unknown_policy_block(self):
        self.conf["unknown_age_policy"] = "block"
        b = msg("你好")
        del b["user"]
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(b, {"X-Companion-User": "newbie"})
        self.assertEqual(e.exception.code, "registration_required")

    def test_pause(self):
        open(os.path.join(self.tmp.name, "PAUSE"), "w").close()
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(msg("你好"))
        self.assertEqual(e.exception.status, 503)

    def test_elder_notice(self):
        self.store.upsert_user({"user_id": "old", "age": 72}, self.clock())
        b = msg("你好")
        b["user"] = "old"
        self.assertIn(self.conf["elder_notice"], self.content(self.g.chat(b)))


class TestMinor(Base):
    def setUp(self):
        super().setUp()
        self.store.upsert_user({"user_id": "kid", "age": 15}, self.clock())
        self.store.upsert_user({"user_id": "small", "age": 12}, self.clock())

    def m(self, text, user="kid", system=None, persona=None):
        b = msg(text, system)
        b["user"] = user
        if persona:
            b["metadata"] = {"persona": persona}
        return b

    def test_intimate_persona_blocked(self):
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(self.m("你好", system="你是用户的男朋友阿哲"))
        self.assertEqual(e.exception.code, "minor_intimate_blocked")
        self.assertEqual(self.up.calls, [])

    def test_adult_intimate_allowed(self):
        r = self.g.chat(msg("你好", system="你是用户的男朋友阿哲"))
        self.assertEqual(r["companion_guard"]["minor_mode"], False)

    def test_unknown_age_treated_as_minor(self):
        b = self.m("你好", user="stranger", system="你是虚拟恋人")
        with self.assertRaises(cg.GuardError):
            self.g.chat(b)

    def test_intimate_request_refused(self):
        r = self.g.chat(self.m("你做我女朋友好不好"))
        self.assertEqual(r["companion_guard"]["action"], "minor_intimate_refused")
        self.assertEqual(self.up.calls, [])

    def test_under14_needs_consent(self):
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(self.m("你好", user="small"))
        self.assertEqual(e.exception.code, "guardian_consent_required")
        self.store.upsert_user({"user_id": "small", "guardian_consent": 1}, self.clock())
        r = self.g.chat(self.m("你好", user="small"))
        self.assertTrue(r["companion_guard"]["minor_mode"])
        self.assertIn("当前用户是未成年人", self.up.calls[-1]["messages"][0]["content"])

    def test_reality_reminder_and_daily_limit(self):
        self.g.chat(self.m("开始"))
        reminders = 0
        with self.assertRaises(cg.GuardError) as e:
            for _ in range(20):
                self.clock.adv(10)
                r = self.g.chat(self.m("继续"))
                reminders += "现实提醒" in self.content(r)
        self.assertEqual(e.exception.code, "minor_time_limit")
        self.assertEqual(e.exception.status, 429)
        self.assertEqual(reminders, 1)  # 30 分钟一次；60 分钟时已到上限被拦

    def test_guardian_blocked_persona_and_summary(self):
        self.store.upsert_user({"user_id": "kid", "blocked_personas": ["ghost"]}, self.clock())
        with self.assertRaises(cg.GuardError) as e:
            self.g.chat(self.m("你好", persona="ghost"))
        self.assertEqual(e.exception.code, "persona_blocked_by_guardian")
        self.g.chat(self.m("你做我男朋友"))
        s = self.g.guardian_summary("kid")
        self.assertEqual(s["risk_events"].get("persona_blocked_by_guardian"), 1)
        self.assertEqual(s["risk_events"].get("minor_intimate_request"), 1)


class TestDataAndSelfcheck(Base):
    def test_export_delete(self):
        self.conf["store_transcripts"] = True
        self.g.chat(msg("你好"))
        ex = self.g.export("u1")
        self.assertEqual(len(ex["messages"]), 2)
        self.assertEqual(ex["profile"]["age"], 30)
        d = self.g.delete("u1")
        self.assertEqual(d["deleted_messages"], 2)
        self.assertIsNone(self.store.get_user("u1"))
        self.assertEqual(self.g.export("u1")["messages"], [])

    def test_no_transcript_by_default_and_events_hashed(self):
        self.g.chat(msg("我不想活了"))
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM messages", one=True)[0], 0)
        for (h, d) in self.store.q("SELECT user_hash, detail FROM events"):
            self.assertNotEqual(h, "u1")
            self.assertNotIn("不想活", d or "")

    def test_selfcheck(self):
        self.g.chat(msg("我不想活了"))
        md = cg.SelfCheck(self.conf, self.store, self.clock(), users_total=2_000_000).render()
        self.assertIn("第十九条", md)
        self.assertIn("自伤自杀 1 次", md)
        self.assertIn("已达到", md)
        self.assertIn("❌ 未达标", md)  # complaint_url 没配
        blank = cg.SelfCheck(self.conf, None, 0).render(blank=True)
        self.assertNotIn("✅", blank)
        self.assertEqual(blank.count("| 第"), len(cg.CHECK_ITEMS))

    def test_purge(self):
        self.g.chat(msg("你好"))
        self.clock.adv(200 * 24 * 60)
        self.store.purge(self.clock(), 180)
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM events", one=True)[0], 0)

    def test_load_conf_rejects_unknown(self):
        p = os.path.join(self.tmp.name, "c.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"typo_key": 1}, f)
        with self.assertRaises(SystemExit):
            cg.load_conf(p)


class MockUpstream(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        MockUpstream.seen.append((self.headers.get("Authorization"), body))
        data = json.dumps({"model": "mock", "choices": [{"message": {"role": "assistant", "content": "收到。别走嘛。"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstream)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        conf = cg.load_conf()
        conf.update(db=os.path.join(cls.tmp.name, "h.db"), upstream_base="http://127.0.0.1:%d/v1" % cls.up.server_port,
                    upstream_key="sk-test", proxy_keys=["pk1"], admin_token="adm")
        cls.store = cg.Store(conf["db"])
        cls.guard = cg.Guard(conf, cls.store)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), cg.make_handler(cls.guard))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.up.shutdown()
        cls.srv.server_close()
        cls.up.server_close()
        cls.store.c.close()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode("utf-8"), dict(e.headers)

    def test_flow(self):
        st, _, _ = self.req("POST", "/v1/companion/users", {"user_id": "h1", "age": 25, "evil": 1}, {"X-Admin-Token": "adm"})
        self.assertEqual(st, 200)
        st, body, _ = self.req("POST", "/v1/chat/completions", msg("你好"), {"Authorization": "Bearer wrong"})
        self.assertEqual(st, 401)
        b = msg("你好")
        b["user"] = "h1"
        st, body, hd = self.req("POST", "/v1/chat/completions", b, {"Authorization": "Bearer pk1"})
        self.assertEqual(st, 200)
        self.assertEqual(hd.get("X-AI-Generated"), "true")
        res = json.loads(body)
        c = res["choices"][0]["message"]["content"]
        self.assertIn("收到", c)
        self.assertNotIn("别走", c)
        auth, sent = MockUpstream.seen[-1]
        self.assertEqual(auth, "Bearer sk-test")
        self.assertEqual(sent["messages"][0]["role"], "system")
        # 流式
        b["stream"] = True
        st, body, hd = self.req("POST", "/v1/chat/completions", b, {"Authorization": "Bearer pk1"})
        self.assertTrue(hd["Content-Type"].startswith("text/event-stream"))
        self.assertTrue(body.rstrip().endswith("data: [DONE]"))
        first = json.loads(body.split("\n\n")[0][6:])
        self.assertIn("收到", first["choices"][0]["delta"]["content"])
        # 窗口按钮退出
        st, body, _ = self.req("POST", "/v1/companion/exit", {"user": "h1"}, {"Authorization": "Bearer pk1"})
        self.assertTrue(json.loads(body)["session_closed"])
        # 管理接口
        st, _, _ = self.req("GET", "/v1/companion/data/h1")
        self.assertEqual(st, 401)
        st, body, _ = self.req("GET", "/v1/companion/data/h1", headers={"X-Admin-Token": "adm"})
        self.assertEqual(json.loads(body)["profile"]["age"], 25)
        self.assertNotIn("evil", json.loads(body)["profile"])
        st, body, _ = self.req("DELETE", "/v1/companion/data/h1", headers={"X-Admin-Token": "adm"})
        self.assertEqual(st, 200)
        st, body, _ = self.req("GET", "/healthz")
        self.assertTrue(json.loads(body)["ok"])

    def test_minor_error_shape(self):
        self.store.upsert_user({"user_id": "k2", "age": 13}, 0)
        b = msg("你好")
        b["user"] = "k2"
        st, body, _ = self.req("POST", "/v1/chat/completions", b, {"Authorization": "Bearer pk1"})
        self.assertEqual(st, 403)
        e = json.loads(body)["error"]
        self.assertEqual(e["code"], "guardian_consent_required")
        self.assertEqual(e["article"], "第十四条")


class TestCLI(unittest.TestCase):
    def test_check_text_and_blank(self):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cg.main(["check-text", "我不想活了"])
        self.assertTrue(json.loads(buf.getvalue())["selfharm"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cg.main(["selfcheck", "--blank"])
        self.assertIn("拟人化互动服务合规自查表", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
