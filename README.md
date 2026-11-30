# DSH · 搜索问答助手

> 仓库：**https://github.com/Mrzhqin/price-agent**
>
> 一个**最小形态 agent**：给它一个问题，它自己决定搜什么、抓哪个页面，把答案摆到你面前。
> 问价格走结构化比价，问资讯走检索加原文。凡是能查到的，都查了再答。

![界面](docs/screenshot-result.png)

---

## 架构

```mermaid
flowchart LR
    U["浏览器 / curl"] -->|SSE 流式| API["FastAPI<br/>/api/chat/stream"]
    API --> LOOP["Agent Loop<br/>想 → 做 → 看结果 → 再想"]

    LOOP -->|"tool_call"| T1["web_search<br/>DeepSeek API + Bing + 360 三路 RRF 融合"]
    LOOP -->|"tool_call"| T2["web_fetch<br/>官方 Fetch API / 本地剥壳抽正文"]
    LOOP -->|"tool_call"| T3["price_compare<br/>种子表 → ZOL → 搜索兜底"]

    T1 --> NET[("公开网页")]
    T2 --> NET
    T3 --> NET

    LOOP -->|"final"| U
```

一条请求的完整生命周期：

```
用户问「iPhone 16 128G 哪家便宜」
  ↓
Agent 循环 step 1：调用 price_compare(product="iPhone 16 128G")
  ↓
  ├─ 种子表命中 → 直接抓 3 个中关村在线详情页
  ├─ 从页面抽出「京东 ¥5099 / 天猫 ¥5308 / Apple ¥7999」
  ├─ 按「型号 + 规格」分组，算同规格价差
  ↓
Agent 循环 step 2：模型拿到结果，生成结论 → 流式推给前端
```

前端能看到每一步：**思考 → 调了什么工具、传了什么参数 → 返回了什么 → 最终结论**。这也是课上最容易讲清楚的部分。

---

## 快速开始

### 方式一：本机直接跑（推荐）

```bash
# 1. 建环境（Python 3.10+ 即可）
conda env create -f environment.yml
conda activate dsh

# 或者用 venv
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 2. 配置（不填 Key 也能跑，会自动切规则版）
cp .env.example .env

# 3. 启动
bash scripts/deploy.sh --check    # 先体检：Python/内存/端口/依赖，只看不动
bash scripts/deploy.sh            # 体检 + 装依赖 + 启动 + 端到端验证

# 想装成开机自启的系统服务（需要 sudo）
bash scripts/deploy.sh --systemd
```

> 手把手的完整步骤（含 Windows 端怎么访问、虚拟网络模式、排查表）见 **[docs/部署手册.md](docs/部署手册.md)**。

打开 `http://<你的机器IP>:8000`。

### 方式二：命令行聊天（推荐演示用）

不需要浏览器，同一个 agent 循环直接跑在终端里。根目录有一个 `dsh` 入口脚本：

```bash
./dsh                                 # 进入交互式聊天，连续多轮对话
./dsh prompt "iPad Air 各平台多少钱"     # 执行一次，输出答案后退出
./dsh prompt "查一下小米15" > report.md  # 把最终答案重定向到文件
./dsh tools                           # 列出已注册的工具
./dsh --config /path/config.json      # 指定用户配置文件（默认 ~/.dsh/config.json）
./dsh --rule                          # 强制规则版，不花 token、断网也能演示
./dsh --help                          # 查看命令说明
```

如果不想用脚本，等价的 Python 写法：

```bash
python -m app.cli
python -m app.cli --rule
python -m app.cli --tools
```

交互长这样：

```
你 > iPad Air 各平台多少钱
[思考] 识别为比价任务，目标商品：iPad Air
[工具] price_compare(product='iPad Air')
[结果] price_compare · 京东 ¥3,699；天猫 ¥3,799；Apple ¥4,799
[回答] ...
```

支持 `/tools` `/mode` `/clear` `/help` `/quit`，多轮对话会带上最近 6 轮上下文。

> 被重定向到文件时（`> report.md`），终端只输出最终答案，不带 `[思考]/[工具]` 这些过程行。

### 方式三：Docker

```bash
docker compose up -d --build
```

### 冒烟测试

```bash
bash scripts/smoke_test.sh
```

会依次打 `/health`、`/api/tools`、`/api/compare`，任何一环不对会直接报出来。

---

## 三种演示场景（课上照着点）

### 场景 1：网页抓取 —— 证明 web_fetch 是真的

输入一个网址，agent 会识别成「读网页」任务：

```
帮我读一下 https://detail.zol.com.cn/cell_phone/index1950439.shtml 讲了什么
```

看点在事件流里：`web_fetch` 一行打印出 **HTTP 状态码、正文字数、耗时**，这些是真实抓取的证据，编不出来。

### 场景 2：搜索 —— 证明 web_search 是真的

```
搜索 小米15 最新评测
```

agent 先调 `web_search` 拿到结果列表（会显示用了哪个引擎、耗时多少毫秒），
再顺手调 `web_fetch` 把第一条读成正文。**一次提问，两个工具都跑了一遍。**

### 场景 3：比价 —— 三个工具串起来

```
小米15 哪个平台便宜
```

输出会按「型号 + 规格」分组，每组给最低价和价差：

```
【小米15 · 12GB/256GB】
• 京东 ¥3,599  ← 最低
• 天猫 ¥3,999
  → 同规格价差 ¥400（约 10%），在 京东 买最划算
```

> 为什么一定要按规格分组？因为「小米15」和「小米15 Ultra」都是 12GB/256GB，
> 混在一张表里比价，会得出「Ultra 比 小米15 还便宜」的荒唐结论。这个坑我踩过，代码里留了注释。

---

## 三个工具

| 工具 | 做什么 | 关键设计 |
| --- | --- | --- |
| `web_search` | 关键词检索网页 | **三路并行 + RRF 融合**：DeepSeek 官方搜索 API（配了 key 时）+ Bing + 360；同域最多留 2 条防霸屏；5 分钟 TTL 缓存 |
| `web_fetch` | 抓 URL 抽正文 | 配了 key 时先走 DeepSeek Fetch API（直接拿干净 Markdown），失败回落本地解析；SSRF 防护；GBK 兜底；按「文本密度」挑主块 |
| `price_compare` | 商品名 → 价格矩阵 | 五级链路 S/A/A2/A3/A'/B，任一级成功即停；按型号+规格校验报价；只缓存成功结果 |

工具 schema 只定义一次（`app/tools/registry.py`），**喂给模型和执行实际调用的是同一份**，避免两处漂移。

### 多搜索引擎是怎么融合的

早期版本是「Bing 够了就不查 360」，那只是 failover，不算融合。现在的做法是**几路并行发请求，结果按 Reciprocal Rank Fusion 合并**：

1. 并行请求三路：DeepSeek 官方 Search API（`POST /v1/tools/search`）、`www.bing.com/search`、`m.so.com/s`
2. 每个引擎的第 N 名得 `1/(60+N)` 分，同一个 URL 在多路都出现就把分数累加；官方 API 的结果额外乘 1.6 的权重
3. 按总分排序取前 K 条，命中的引擎记在 `engine` 字段里（`deepseek`、`bing,so360` 这种）

这样排在前面的，是「几路都觉得靠前」的页面，比单引擎的第一名更可信。实测「FastAPI 依赖注入」：三路各出 5～6 条，融合后第 1 名是 Bing + DeepSeek 双命中的页面，2、3 名是 Bing + 360 双命中的。

失败的引擎不影响整体——某一路限流、余额不足或超时，其余结果照样返回，`engines_used` 里如实反映这次到底用了谁。

**官方 API 是可选的**：不配 `SEARCH_API_KEY` 就自动退回 Bing + 360 两路抓页，功能和之前完全一样，不需要任何付费账号。配了之后能搜到以前抓页抓不到的品类——比如「牛奶」，Bing/360 只给伊利官网和股票页，官方搜索能返回品牌榜单和评测文章。

---

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查 + 当前是规则版还是模型版 |
| GET | `/api/tools` | 工具清单（就是喂给模型的那份 schema） |
| POST | `/api/chat` | 非流式，一次性返回全部事件，curl 好测 |
| POST | `/api/chat/stream` | SSE 流式，前端用这个 |
| POST | `/api/compare` | 跳过 agent 直接比价，排查抓取链路时用 |

页面支持 `?q=商品名` 自动开跑，课上直接甩链接：

```
http://<IP>:8000/?q=iPhone%2016%20128G
```

---

## 两种运行模式

| 模式 | 触发条件 | 行为 |
| --- | --- | --- |
| **模型版** | `.env` 里配了 `LLM_API_KEY` | 真·LLM 驱动，模型自己决定调哪个工具、几次 |
| **规则版** | 没配 Key / 配了 `FORCE_MOCK=1` | 规则识别意图，循环结构完全一样，只是「想」这一步换成规则 |

规则版不是缩水版，是**保险丝**。课上最怕的是断网、欠费、模型抽风，规则版保证演示永远有输出。
两种模式走的是同一套工具和同一套事件流，前端不用分情况处理。

切换模型只改三行 `.env`，兼容任何 OpenAI 协议的服务：

```bash
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=sk-xxx
LLM_MODEL=deepseek-chat
```

也支持读 **`~/.dsh/config.json`**（和课上那套 harness 的用户配置位置一致）。
三种来源的优先级是：

```
环境变量  >  ~/.dsh/config.json  >  项目 .env  >  代码默认值
```

里面的字段名做了宽松兼容，下面这种写法直接能用：

```json
{
  "connection": {
    "baseUrl": "https://api.deepseek.com/v1",
    "apiKey": "sk-xxx",
    "model": "deepseek-flash"
  }
}
```

想临时换一份配置，用 `--config` 指定文件即可：

```bash
./dsh --config ./my-config.json
```

---

## 接入 Claude Code 风格的网关（Anthropic 协议）

有些中转网关（比如 Claude Code 用的那种）只提供 **Anthropic Messages 协议** `/v1/messages`，
没有 OpenAI 的 `/chat/completions`。项目内置了协议转换层，所以两种都能接，agent 循环不需要改。

```bash
LLM_BASE_URL=http://<网关地址>:3000
LLM_API_KEY=sk-xxxxx
LLM_MODEL=deepseek-v4.1-flash
LLM_PROTOCOL=anthropic
```

动手之前先确认网关真的活着：

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://<网关>/v1/messages \
  -H 'Content-Type: application/json' \
  -H 'x-api-key: sk-xxx' -H 'anthropic-version: 2023-06-01' \
  -d '{"model":"deepseek-v4.1-flash","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}'
```

返回 `200` 才说明服务在。如果返回的是 nginx 的 `404 Not Found` 页面，那是**只有 nginx 在前面、
后端网关没挂起来**，跟客户端配置无关。

协议转换有三个点特别容易踩，代码里都收在 `app/agent/llm.py`：

1. `system` 是顶层字段，不能塞进 `messages`；
2. 工具调用是 `tool_use` block，参数是**对象**而不是 JSON 字符串；
3. 工具结果是 user 消息里的 `tool_result` block，相邻的必须**合并成一条**——Anthropic 要求 user/assistant 严格交替。

认证头也不一样：Anthropic 用 `x-api-key`，不是 `Authorization: Bearer`。

---

## 反爬这块踩过的坑

这些不是理论，是这台机器上真实撞出来的：

1. **ZOL 站内搜索长期 502/503** —— 所以做了「种子表 + site: 搜索 + 首页发现 + 分类列表页」四条备选入口，同一份数据换条路进去。
2. **Bing 对中文长句会错误分词** —— 「小米15 报价」会被拆得面目全非，结果全是小米官网子域。所以 `web_search` 的 description 里明确写了「关键词越短越准」。
3. **每个域名只留一条结果会霸屏** —— 早期版本搜「小米15」返回 6 条全是 `mi.com` 子域，后来放宽到同域 2 条。
4. **详情页链接有绝对和相对两种写法** —— 只认绝对路径时，从系列页里一条机型都解析不出来。
5. **详情页路径是按品类分目录的** —— 手机在 `/cell_phone/`，平板在 `/tablepc/`，笔记本在 `/notebook/`。早期正则写死 `cell_phone`，结果「iPad Air」这类商品一条链接都匹配不上、直接报「未抽到报价」。现在统一用 `/[a-z0-9_]+/index\d+\.shtml` 匹配，任何品类的详情页都认。
6. **千分位价格会被截断** —— `\d{1,3}(?:,\d{3})*` 这种写法会把 `4699` 截成 `469`，必须拆成两个互斥分支。

---

## 目录结构

```
price-agent/
├── app/
│   ├── main.py              # FastAPI 入口
│   ├── config.py            # 全部可调参数（限流、超时、步数）
│   ├── agent/
│   │   ├── core.py          # agent 循环（模型版 + 规则版）
│   │   └── llm.py           # OpenAI 兼容客户端，只依赖 httpx
│   ├── tools/
│   │   ├── registry.py      # 工具注册表：schema 与执行同源
│   │   ├── web_search.py    # 三路检索 + RRF 融合 + 缓存
│   │   ├── web_fetch.py     # 抓取 + 正文抽取 + SSRF 防护
│   │   └── price_parse.py   # 价格抽取四级兜底
│   └── routers/chat.py      # SSE / 非流式 / 直连接口
├── web/index.html           # 单文件前端，无构建步骤
├── data/seeds.json          # 已知机型 → 详情页（演示保险）
├── tests/test_tools.py      # 离线单测，不依赖网络
├── demo.ipynb               # 逐工具演示，方便对着学
└── scripts/                 # 启动 / 冒烟测试
```

---

## 五分钟验收

拿到仓库后，按这四步就能判断它是真跑得起来，还是只有一具空壳：

```bash
git clone https://github.com/Mrzhqin/price-agent && cd price-agent
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
python3 -m pytest -q          # 预期 23 passed
python3 -m app.cli --rule     # 输入「iPad Air 各平台多少钱」，约 1 秒出三家报价
```

**不配 `.env` 也能跑**，会自动降级到规则版（关键词路由，不调模型、不花 token）。

想看多引擎融合的实际效果：

```bash
python3 -c "import asyncio; from app.tools.web_search import web_search; r=asyncio.run(web_search('FastAPI 依赖注入')); print(r['engines_used'], r['fusion'], r['count'])"
# 预期：['bing', 'so360'] rrf 10
```

两个引擎都出现在列表里、融合方式是 `rrf`，才说明是并行融合而不是单引擎兜底。

---

## 测试

```bash
pytest -q
```

单测只覆盖**纯函数**（价格解析、商品名抽取、规格分组），不依赖网络，
所以断网也能跑，也不会给别人的服务器添麻烦。

---

## 已知限制

- **覆盖率靠种子表撑**：演示机型的报价最稳。没写进 `data/seeds.json` 的机型，靠后三级链路去撞，命中率不稳定。
- **价格是页面快照**：抓到的是页面当时写的价格，不等于下单时的到手价（券、满减不算）。
- **规则版不理解复杂问法**：它只会切关键词。「帮我分析一下这几款里哪个适合学生」这类问题得用模型版。
