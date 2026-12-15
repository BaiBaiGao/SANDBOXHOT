# 同济平台 LLM 调用教程（含换用另一个账号的 Key）

SANDBOXHOT 的所有模型调用都走同济大学人工智能平台。这份说明讲三件事：平台怎么调用、本项目的代码怎么调、怎么换用或借用另一个账号（比如同学）的 Key。

## 1. 平台的基本情况

| 项目 | 内容 |
|---|---|
| 地址 | `https://agi.tongji.edu.cn/v1` |
| 协议 | OpenAI 兼容：`POST /v1/chat/completions` 对话，`POST /v1/embeddings` 向量，`GET /v1/models` 查模型列表 |
| 鉴权 | 请求头 `Authorization: Bearer sk-...`，Key 通常以 `sk-` 开头 |
| 网络 | 只对校园网和学校 VPN 开放。校外不连 VPN 会连不上或返回 403 |
| 额度 | 每个账号每周 1000 积分，所有模型共用，不累积到下周 |
| 计价 | 积分/百万 tokens，分输入、缓存命中、输出三档，单价抄在 [`config/settings.json`](config/settings.json) 的 `prices` 里 |

额度跟着 Key 所属的账号走。用同学的 Key，花的就是同学账号的积分，和你自己的 1000 积分无关。VPN 账号和 API Key 是两回事：VPN 只负责让你连进校园网，用谁的账号连都行。

## 2. 本项目的代码怎么调

| 文件 | 作用 |
|---|---|
| [`sandboxhot/config.py`](sandboxhot/config.py) | `api_key()` 读环境变量 `TONGJI_API_KEY`，没有就读仓库根目录的 `.env`。`base_url()` 默认用 settings 里的地址，可以用 `TONGJI_BASE_URL` 覆盖 |
| [`sandboxhot/llm.py`](sandboxhot/llm.py) | `LLM.chat()` 发对话请求，`LLM.embed()` 发向量请求，`LLM.list_models()` 查模型 |
| [`sandboxhot/budget.py`](sandboxhot/budget.py) | 额度账本：调用前估算并检查，调用后按返回的 `usage` × 单价记账 |
| [`config/settings.json`](config/settings.json) | 每个用途用哪些模型、思考强度、单价、每周上限 |

一次 `chat()` 调用的过程：

1. 按 `settings.json` 里 `models[用途]` 的顺序挑模型，比如精选用 `DeepSeek-V4.1-Flash`，不行再换 `MiMo-V2.6-Flash`。
2. 先估算这次大约花多少积分，滚动 7 天总花费或单次运行花费超过上限就不发请求。
3. 发出请求，请求体就是标准的 OpenAI 格式，外加平台支持的 `reasoning_effort`（思考强度，来自 `settings.json` 的 `reasoning`）：

   ```json
   {
     "model": "GLM-5.3",
     "messages": [{"role": "system", "content": "..."}, {"role": "user", "content": "..."}],
     "max_tokens": 1200,
     "temperature": 0.2,
     "stream": false,
     "reasoning_effort": "low"
   }
   ```

4. 看返回状态：
   - 401：Key 无效或停用，本次运行停止调用模型。
   - 403：不在校园网/VPN，或这个账号没开通该模型，本次停止。
   - 429：额度用完或并发超限，本次停止，下次运行再试。
   - 400、404：模型名不对或参数不支持，换列表里的下一个模型。
   - 5xx：等几秒重试，最多 3 次。
5. 成功后从 `choices[0].message.content` 取文本，按 `usage` 记账。

## 3. 向同学要什么

- **一个 API Key**。他在同济 AI 平台网页上登录后生成。平台如果支持一个账号建多个 Key，最好单独建一个给你，以后不用了他可以直接删掉，不影响他自己的。
- **说好每周你最多用多少积分**。他自己的调用也从这 1000 里扣，你用多了他就不够用。他可以在平台的“消费明细”里看到每一笔（平台只保留 7 天）。
- **确认他开通了你要用的模型**。不同账号开通的模型可能不一样，拿到 Key 后用下面第 4 节的方法查一下。

借用前先确认平台规定允许这样做。Key 出了问题，算的是他的账号。

## 4. 先验证同学的 Key（不花积分）

连上校园网或学校 VPN，在仓库目录打开 PowerShell。下面这样设置的环境变量只在当前窗口有效，并且优先于 `.env`，所以不会动到你自己存的 Key：

```powershell
$env:TONGJI_API_KEY = "sk-同学的Key"
```

```powershell
py run.py check
```

它会列出这个 Key 能用的模型，并提示 `settings.json` 里哪些模型这个账号没开通。查完关掉窗口，或者运行下面这句，就恢复成用你自己的 Key：

```powershell
Remove-Item Env:TONGJI_API_KEY
```

## 5. 在你自己的脚本里用同学的 Key

建议给同学的 Key 起一个单独的环境变量名，比如 `TONGJI_KEY_B`，免得和你自己的混在一起。只在当前 PowerShell 窗口有效：

```powershell
$env:TONGJI_KEY_B = "sk-同学的Key"
```

想长期保存（以后新开的窗口都有效）就用 `setx`，设置完要重开窗口：

```powershell
setx TONGJI_KEY_B "sk-同学的Key"
```

### 方法 A：只用 Python 标准库，不用装任何东西

```python
import json
import os
import urllib.request

BASE = "https://agi.tongji.edu.cn/v1"
KEY = os.environ["TONGJI_KEY_B"]

def chat(prompt, model="DeepSeek-V4.1-Flash", max_tokens=800):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{BASE}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    print("用量：", data.get("usage"))
    return data["choices"][0]["message"]["content"]

print(chat("用一句话介绍你自己"))
```

### 方法 B：用 openai 官方 SDK

先装一次：

```powershell
py -m pip install openai
```

```python
import os
from openai import OpenAI

client = OpenAI(api_key=os.environ["TONGJI_KEY_B"], base_url="https://agi.tongji.edu.cn/v1")

resp = client.chat.completions.create(
    model="GLM-5.3",
    messages=[{"role": "user", "content": "用一句话介绍你自己"}],
    max_tokens=800,
    extra_body={"reasoning_effort": "low"},  # 平台的思考强度参数；不需要思考的模型写 "none" 或删掉这行
)
print(resp.choices[0].message.content)
print(resp.usage)
```

### 方法 C：其他支持 OpenAI 接口的软件

Cherry Studio、Chatbox、各种编辑器插件，只要能填“自定义 OpenAI 接口”，就填：

- API 地址 / Base URL：`https://agi.tongji.edu.cn/v1`
- API Key：同学的 Key
- 模型名：照 `py run.py check` 列出来的名字原样填，大小写要一致

## 6. 让 SANDBOXHOT 改用同学的 Key（可选）

如果想把网站流水线的消耗挪到同学的账号上，把你自己的 1000 积分全部留给自己用，按下面改。按云端账本，流水线最近四周每周花 100 到 450 积分不等，上限是 800。

**云端（GitHub Actions，现在主要靠它）**：仓库 Settings → Secrets and variables → Actions，把 `TONGJI_API_KEY` 改成同学的 Key。`TONGJI_VPN_USER`、`TONGJI_VPN_PASS` 继续用你自己的统一身份认证账号，不用改。

**笔记本**：把仓库根目录 `.env` 里 `TONGJI_API_KEY=` 后面换成同学的 Key，或者重新运行一次：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\set_key.ps1
```

**每周上限**：[`config/settings.json`](config/settings.json) 里 `budget.pipeline_weekly_cap`（现在是 800）是流水线自己给自己定的上限。换成同学的 Key 后，改成你们说好的数，比如 300。要注意两点：

- 这个账本不区分 Key。换 Key 之前 7 天里用你自己 Key 花的积分，也会算进这个上限，7 天后自然滚出去。
- 笔记本和云端共用这一个上限（笔记本会把 `data/cloud-usage.json` 一起算进去）。

想换回来，把上面几处改回你自己的 Key 就行。

## 7. 常见报错

| 现象 | 原因和办法 |
|---|---|
| 连不上、超时、`getaddrinfo failed` | 不在校园网。先连学校 VPN，可以用 `nslookup agi.tongji.edu.cn` 看是不是解析到 `10.` 开头的校内地址 |
| 401 | Key 填错、少了 `Bearer `、或者同学把 Key 删了 |
| 403 | 没连 VPN，或者这个账号没开通这个模型 |
| 404 / 400 | 模型名写错（注意大小写），或者传了这个模型不支持的参数 |
| 429 | 这个账号本周积分用完了，或者同时发的请求太多。额度用完只能等下周恢复，或者换另一个账号的 Key |
| 返回里没有 `usage` | 本地没法记账，以平台“消费明细”为准 |

## 8. Key 的安全

- Key 只放在环境变量或 `.env` 里。`.env` 已被 `.gitignore` 忽略。
- 不要把 Key 写进脚本再提交，也不要贴到聊天记录、截图或公开文档里。提交前可以运行 `py run.py guard`，它会查出 `sk-...` 格式的字符串。
- 同学的 Key 一旦泄露，花的是他的积分。发现泄露就让他在平台上删掉重建。
