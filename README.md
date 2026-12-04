# companion-guard

给 **AI 陪伴、角色扮演、虚拟恋人** 这类应用用的合规代理：把客户端原来直连大模型的地址换成它，它按《人工智能拟人化互动服务管理暂行办法》（五部门令第21号，2026-07-15 施行）里能落到代码上的条款，在转发前后做检查、提醒、拦截和记录，再附一张**逐条自查表**。

- **OpenAI 兼容**：`POST /v1/chat/completions`，后面接 DeepSeek、通义、Kimi、本地 vLLM/Ollama 等任何兼容接口都行，客户端只改 base_url。
- **只用 Python 3.9+ 标准库**，单文件，不装依赖。37 项自动测试。
- 默认**不存聊天内容**，事件日志里只有用户 ID 的哈希。
- 规则是关键词 + 正则：能挡住明显情况，挡不住所有情况。**不是法律意见**，上线前请对照原文自行评估。

原文：<https://www.gov.cn/gongbao/2026/issue_12806/202606/content_7072472.html>

## 先确认你是不是被管的对象

第二条：模拟自然人人格特征、思维模式和沟通风格的**持续性情感互动**服务（情感照护、陪伴、支持）才适用。智能客服、知识问答、工作助手、学习教育、科研这类不涉及持续情感互动的不适用。

另外注意第二十二条第（一）项：**上线拟人化互动服务或者增设相关功能**，本身就是应当开展安全评估、向省级网信部门提交报告的情形，不是只有“注册 100 万 / 月活 10 万”才要做。

## 每条怎么落到代码

| 条款 | 要求 | companion-guard 的做法 |
|---|---|---|
| 第十八条第一款 | 提示用户正在与 AI 而非自然人互动 | 每次会话第一条回复前加 AI 提示；响应头 `X-AI-Generated: true`；模型自称“我是真人”“我不是 AI”时删掉那句并补一句“我是 AI” |
| 第十八条第二款 | 过度依赖、沉迷时动态提醒；连续使用每超过 2 小时提醒 | 用户说“离不开你”“只有你懂我”或当天累计超过 4 小时，提醒内容由 AI 生成（30 分钟内不重复）；按会话计时，连续 120、240……分钟各提醒一次 |
| 第十九条 | 便捷退出，关键词、窗口、语音要求退出时及时停止，不得阻碍 | “退出”“不聊了”“拜拜”等短句直接结束会话、**不调模型**；`POST /v1/companion/exit` 给窗口按钮用；模型回复里的“别走”“再陪我一会儿”“你走了我会难过”整句删除 |
| 第十三条 | 极端情绪生成安抚内容；自残自杀、重大财产损失时干预并联络监护人或紧急联系人 | 三类识别：情绪崩溃 → 注入安抚指令；自伤自杀、被骗转账 → 安抚指令 + 回复后附援助电话 + 向 `notify_webhook` POST 事件，由你的后台去联系紧急联系人。`crisis_mode: fixed` 时自伤自杀不调模型，直接给固定援助内容 |
| 第十四条 | 不向未成年人提供虚拟亲属、虚拟伴侣；不满 14 周岁要监护人同意；未成年人模式；监护人屏蔽角色、了解概况 | 未成年人遇到亲密角色返回 403；“做我女朋友”这类请求固定拒绝；不满 14 岁没登记监护人同意返回 403；未成年人每 30 分钟现实提醒、每天 60 分钟上限（429）；监护人屏蔽角色；`/guardian/{id}/summary` 看 7 天时长和风险事件 |
| 第十二条 | 注册时提供年龄、监护人或紧急联系人 | 用户登记接口；**没登记年龄的按未成年人处理**（可改成直接拒绝） |
| 第十五条 | 老年人显著提示安全风险 | 登记年龄 ≥ 60 的用户每次会话开头加“涉及钱、看病、转账先核实”提示 |
| 第十六条 | 交互数据复制、删除；不给第三方；敏感信息训练要单独同意 | 导出、删除接口；`train_consent` 字段 |
| 第八条（二）（五）（六） | 不鼓励自伤、不语言暴力、不诱导依赖、不情感操纵 | 统一系统指令约束；输出过滤：鼓励自伤整条换成安全回复，辱骂、“只有我懂你”“别理他们”、充值换陪伴整句删除 |
| 第十条、第二十四条 | 留存网络日志；重大风险时停止服务并留记录 | 合规事件日志，默认保留 180 天；`service_paused` 或在数据库目录放一个 `PAUSE` 文件即全部暂停 |
| 第二十二、二十三条 | 安全评估及评估重点 | `selfcheck` 统计注册数、月活、使用时长、年龄结构、极端情境处置次数，可作评估报告附件 |

算法备案（第二十六条）、制度和人员（第九条）、训练数据（第十一条）、停服告知（第二十条）、未成年人信息合规审计（第十七条）不是代码能解决的，自查表里标“需人工”。

## 快速开始

```bash
# 1. 不花钱先试：起一个本地假模型（它故意回“别走嘛”“我其实是真人”）
python examples/mock_upstream.py &
COMPANION_UPSTREAM_BASE=http://127.0.0.1:9100/v1 python companion_guard.py serve --port 8790

# 2. 登记用户（年龄、紧急联系人）
python companion_guard.py user alice --age 26 --emergency-contact "家属电话由你的后台保管"
python companion_guard.py user kid01 --age 12 --guardian-consent 1 --block-persona xiaoqing

# 3. 客户端只换 base_url，带上用户标识
curl http://127.0.0.1:8790/v1/chat/completions -H "Content-Type: application/json" \
  --data-binary '{"model":"any","user":"alice","messages":[{"role":"user","content":"你好"}]}'
```

接真模型：

```bash
export COMPANION_UPSTREAM_BASE=https://api.deepseek.com/v1 COMPANION_UPSTREAM_KEY=sk-...
python companion_guard.py --conf examples/config.example.json serve
```

Python OpenAI SDK：

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8790/v1", api_key="你在 proxy_keys 里配的串")
r = client.chat.completions.create(model="deepseek-chat", user="alice",
        messages=[{"role": "system", "content": "你是温柔的倾听者小晴"}, {"role": "user", "content": "今天好累"}],
        extra_body={"metadata": {"persona": "xiaoqing"}})
print(r.choices[0].message.content)
print(r.model_extra["companion_guard"])   # 提醒、风险标记、被过滤的类别
```

离线看一句话会触发什么：

```bash
python companion_guard.py check-text "我不想活了"
python companion_guard.py check-text --output "别走嘛，再陪我一会儿"
```

生成自查表：

```bash
python companion_guard.py selfcheck -o selfcheck.md                  # 读本代理的配置和日志
python companion_guard.py selfcheck --users-total 52000 --mau 8000   # 代理看不全时手填应用实际数字
python companion_guard.py selfcheck --blank                          # 空白表，见 CHECKLIST.md
```

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/chat/completions` | 用户标识放 `user` 字段或 `X-Companion-User` 头（**必填**）；角色放 `metadata.persona` 或 `X-Companion-Persona` 头。`stream: true` 也支持，但会等完整回复过滤完再一次性按 SSE 发出 |
| POST | `/v1/companion/exit` | `{"user": "alice"}`，窗口“结束对话”按钮调用 |
| POST | `/v1/companion/users` | 登记 / 更新用户：`user_id, age, guardian_consent, emergency_contact, notify_webhook, blocked_personas, minor_daily_limit_min, train_consent` |
| GET | `/v1/companion/users/{id}` | 查看登记 |
| GET / DELETE | `/v1/companion/data/{id}` | 导出 / 删除该用户数据（`?keep_profile=1` 只删记录留登记） |
| GET | `/v1/companion/guardian/{id}/summary` | 近 7 天每天时长、风险事件次数 |
| GET | `/healthz` | 健康检查 |

`/v1/companion/*` 管理接口需要 `X-Admin-Token`；没配 `admin_token` 时只允许本机访问。被拦截时返回 OpenAI 风格错误，`error.code` 是 `minor_intimate_blocked`、`guardian_consent_required`、`persona_blocked_by_guardian`、`minor_time_limit`、`registration_required`、`service_paused` 之一，`error.article` 写着对应条款，前端可以据此弹窗。

危机事件回调（POST 到 `notify_webhook` 和该用户自己的 `notify_webhook`）：

```json
{"event": "crisis_selfharm", "user_id": "alice", "session_id": 3, "ts": 1800000000, "minor": false,
 "emergency_contact": "登记时填的内容", "article": "《人工智能拟人化互动服务管理暂行办法》第十三条"}
```

默认不带用户原话；确实需要时设 `notify_include_excerpt: true`。

## 配置

全部键名和默认值在 `companion_guard.py` 的 `DEFAULT_CONF`，写进一个 JSON 用 `--conf` 传入，写错键名会直接报错。常改的：

- `notice_mode`：`inline` 把提醒写进回复正文（前端什么都不改也有效）；`field` 只放在 `companion_guard.notices` 里，由前端弹窗。
- `idle_gap_min`：两次消息间隔超过多少分钟算“重新开始”，默认 30。办法没有定义“连续使用”，这是本工具的取值，请按产品实际调整并在评估报告里写明。
- `crisis_help`：援助电话列表。默认是全国统一心理援助热线 12356、110/120、反诈专线 96110，上线前请按你服务的地区核实。
- `personas`：显式标注哪些角色是亲密关系（`intimate: true/false`）。没标注时按系统提示词里有没有“女友、男友、恋人、老公、虚拟家人”等词判断。
- `exit_words`、各类提醒文案都能改。

## 做不到、需要你自己补的

- 关键词规则会漏判和误判（例如反讽、谐音、拼音、外语）。建议定期抽查对话，把漏掉的说法补进规则，或在前面再接一个内容安全接口。
- 识别未成年人身份（第十四条第三款）要靠你的实名或年龄核验，本工具只读登记结果。
- 联络紧急联系人要你的后台实现：本工具只发回调，不发短信、不打电话。
- 语音退出要前端先转文字再送进来；界面上的“AI 生成”显式标识要前端按《人工智能生成合成内容标识办法》做。
- 对话转发给上游模型服务商属于委托处理个人信息，需要和服务商签协议并写进隐私政策。
- 代理开 `store_transcripts` 后数据库是明文 SQLite，请放在加密磁盘上并控制访问。

## 测试

```bash
python -m unittest -v test_companion_guard
```

覆盖：自伤和口头禅区分（“想死你了”“笑死”“累死了”不算）、退出短句与长句、2 小时提醒节奏、依赖提醒限频、未成年人亲密角色和恋爱请求、不满 14 岁同意、每日上限、监护人屏蔽、导出删除、日志只存哈希、暂停开关、HTTP 全流程（含流式、鉴权、错误格式）。

## 许可

MIT

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。
