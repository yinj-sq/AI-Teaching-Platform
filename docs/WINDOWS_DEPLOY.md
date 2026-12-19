# Windows 部署与使用指南（小白版）— AI Teaching Platform V6.4.1

这份文档假设你**完全没接触过服务器**。每个步骤都写成三件事：
**做什么 → 具体怎么做 → 正常应该看到什么**。照着从上往下做即可。
遇到"看到的和写的不一样"，直接翻到 [第六部分 常见问题速查表](#第六部分-日常维护与排障)。

> 用国产系统（麒麟 / 统信 UOS / openEuler）？请看 [信创_DEPLOY.md](信创_DEPLOY.md)。
> 只是想在个人电脑上试玩？跳到 [2.5 绿色版试玩](#25-不想装安装包先试玩绿色版)。

---

## 第一部分：认识平台（2 分钟，看懂再动手）

平台就是**两个网页**，装在一台电脑（以后就叫"服务器"）上：

- **老师后台**：管班级、学生、作业、AI 模型（老师登录）
- **学生端**：学生用 AI 聊天、写代码、生成图片视频（学生登录）

学生用的 AI 是老师买的。为了不让付费密钥泄露，平台做了两层钥匙：

| 名词 | 通俗解释 |
|---|---|
| **上游 API Key（主 Key）** | 你在 AI 服务商（DeepSeek、通义、Kimi、或中转站）花钱买的密钥。填进平台后，学生的 AI 消耗都算它头上。**它永远不出服务器。** |
| **Base URL** | 这家 AI 服务的网址，一般是 `https://xxx.com/v1` 这种样子 |
| **虚拟 Key** | 平台给每个学生自动发的"小钥匙"，学生只能通过平台用 AI，碰不到真密钥 |
| **沙箱** | 学生写代码的运行"隔离房间"，学生的代码碰不到服务器文件 |

**部署方式一句话**：个人电脑试玩 = 双击 `start.bat`；学校正式用 = 装安装包 + 注册服务。

---

## 第二部分：安装（约 30 分钟）

### 2.1 先装 3 个"地基"软件

准备一台 Windows 电脑（建议 8 核 / 8GB 内存以上，Win10/Win11 64 位）。

| 软件 | 干什么用的 | 去哪下载 | 装完怎么确认 |
|---|---|---|---|
| **MongoDB**（7.0 及以上） | 存数据（学生、作业、成绩） | https://www.mongodb.com/try/download/community （选 .msi） | 按 `Win+R` 输 `services.msc`，找到 MongoDB 服务，状态是"正在运行" |
| **Python 3.11 及以上** | 运行平台后端 | https://www.python.org/downloads/ **安装时务必勾选 "Add Python to PATH"** | 打开 cmd，输 `python --version`，能看到版本号 |
| **Nginx**（只有"正式对外"才需要） | 网站的"前台接待" | https://nginx.org/en/download.html 推荐解压到 `C:\nginx`，版本 ≥ 1.25.1 | 试玩和不配域名时**可以先不装** |

> 三个都装完、MongoDB 服务在运行，再进入下一步。

### 2.2 运行安装包

**做什么**：双击 `AI-Teaching-Platform-V6.4.1-Setup.exe`，一路点"下一步"。

**正常应该看到**：进度条走完，安装到 `C:\AITP`（默认路径，不建议改）。

安装器会自动帮你做 5 件事：

1. 把程序文件复制到 `C:\AITP`
2. 创建配置文件 `C:\AITP\deploy\.env`（**已有配置不会被覆盖**，升级安全）
3. 随机生成 4 个安全密钥：`SECRET_KEY`、**管理员密码**、`SANDBOX_AUTH`、`MONGO_ROOT_PASSWORD`
4. 建好 Python 虚拟环境并装齐依赖（这一步最慢，耐心等）
5. 把密钥文件权限收紧（只允许系统账户与当前用户读取）

> ⭐ **最要紧的一个文件**：`C:\AITP\deploy\admin_credentials.txt`
> 里面是你的**管理员账号和密码**，下一步登录后台就要用。

### 2.3 确认服务已启动（安装器会自动注册）

安装器默认会自动完成：初始化沙箱权限 → 注册 Windows 服务 **AI-Teaching-Backend** →
启动后端并做健康检查。正常时安装窗口最后显示 **HTTP 健康检查成功**（服务脚本输出为
`[OK] Backend is healthy.`）。

- 沙箱初始化在大型 Python 目录下可能要几分钟，每 10 秒提示一次"仍在处理中"，**属正常，不要重复运行**。
- 若安装器提示服务注册/健康检查失败：右键 `C:\AITP\install-service.bat` → **以管理员身份运行**
  重新注册；失败原因见 `C:\AITP\logs\install-service.log` 与 `sandbox-setup.log`。
- 若沙箱初始化失败，安装器会中止安装（程序文件已复制）——按日志提示修复后，
  重新运行安装包或该脚本即可。

平台服务开机自动启动，崩溃会自动重启（沙箱初始化与失败详情写入 `C:\AITP\logs\`）。

### 2.4 检查装好了没有（3 个检查点）

**做什么与正常现象**：

1. 在本机浏览器打开 `http://127.0.0.1:8000`（别的电脑用 `http://这台电脑的IP:8000`）
   → 能看到登录页
2. 用 `admin_credentials.txt` 里的账号密码登录
   → 能看到后台"总览"页
3. 浏览器再打开 `http://127.0.0.1:8000/api/health`
   → 显示 `{"status":"ok"}`

三个都过了 = 安装成功。接下来进入第三部分开通 AI。

### 2.5 不想装安装包，先试玩？（绿色版）

**做什么**：双击项目根目录的 `start.bat`。

它会自动建环境、装依赖、生成密钥，然后启动。访问地址和检查点与 2.4 相同。
注意：`start.bat` 是"前台试运行"（关窗口就停），**正式教学请用 2.3 的服务方式**
（服务方式才有开机自启和代码沙箱的完整隔离）。

---

## 第三部分：开通 AI（老师第一次配置，约 5 分钟）

### 3.1 先改掉初始管理员密码

后台左侧「系统配置 → 账号设置」→ 改成你自己的密码。
（初始密码自动生成在 `admin_credentials.txt`，改完原文件可以留着或删掉）

### 3.2 填入上游密钥和网址（AI 的"总开关"）

**做什么**：后台左侧「系统配置」→ 填两项 → 保存：

| 填什么 | 例子 |
|---|---|
| 主 API Key（`MASTER_API_KEY`） | 你在 AI 服务商买的密钥，通常 `sk-` 开头 |
| 聚合平台 Base URL（`AGGREGATOR_BASE_URL`） | 如 `https://api.deepseek.com/v1` 或中转站给你的地址 |

**正常现象**：保存后按提示重启一次服务（后台页面上有说明）。

> 没填这两项也能正常登录后台、建班级——只是学生用 AI 时会提示"尚未配置上游 API Key"。
> 这是有意设计：**先装好、再配钥匙**，避免把空配置发出去。每个模型也可以单独配自己的密钥，
> 单独配了的模型不受主钥匙影响。

### 3.3 添加或启用模型（学生能不能用，全看这一步）

**做什么**：后台左侧「模型管理」。路上有三种拿到模型的方式，任选：

1. **手动添加**：点「添加模型」，填模型 ID（如 `deepseek-flash`）和显示名称
2. **自动同步**：点「同步模型」，平台会从你的 Base URL 拉取该服务商支持的模型列表
3. **每条都测**：点模型行上的「测试」按钮，平台会发一条极短请求验证通不通

**正常现象**：⭐ **新加进来的模型默认是"停用"状态**——勾选它，点「批量启用」，
学生端的下拉框里才会出现它。

> **2026 年 12 月主流模型速查**（模型 ID 会随服务商更新，以同步列表为准）：
> - **DeepSeek**：`deepseek-flash`（1M 上下文、支持工具调用/图像理解）、`deepseek-v4-pro`；
>   旧名 `deepseek-chat` 已不再是最新模型。OpenAI 地址 `https://api.deepseek.com/v1`，
>   Anthropic 地址 `https://api.deepseek.com/anthropic`。
> - **MiniMax**：`MiniMax-M4`、`MiniMax-M3.1-Flash`（语言）；`MiniMax-H3`（视频 V2）；
>   `MiniMax-H3-Image`（图片）；`speech-2.8-hd`（语音合成）、`asr-1.0`（语音识别）。
>   **新域名是 `https://api.minimax.cn/v1`**（国际站 `https://api.minimax.io/v1`），
>   Anthropic 兼容地址 `https://api.minimax.cn/anthropic`。
> - **Agnes AI**：`agnes-3.0-flash`、`agnes-3.0-pro`（语言）；`agnes-image-2.5-flash`（图像）；
>   `agnes-video-2.5`、`agnes-video-2.5-flash`（视频）。国内站 Base URL
>   `https://api.agnes-ai.cn/v1`，国际站 `https://apihub.agnes-ai.com/v1`。
> - **Google Gemini**（2026 年 12 月联网核对，模型以官方同步列表为准）：
>   对话/编程用 OpenAI 兼容入口 —— Base URL 填
>   `https://generativelanguage.googleapis.com/v1beta/openai`（只填
>   `https://generativelanguage.googleapis.com/v1beta` 或根地址，平台也会自动补
>   `/openai/chat/completions`），模型如 `gemini-3.5-flash`、`gemini-3.1-pro-preview`、
>   `gemini-3-flash-preview`、`gemini-3.1-flash-lite`；OpenAI 兼容层是 beta，不支持
>   `/v1/responses`，不要选 Responses/Anthropic 协议。
>   图像选协议「图像 · Google Gemini 原生」、Base URL 填
>   `https://generativelanguage.googleapis.com/v1beta`，模型如 `gemini-3.1-flash-image`
>   （Nano Banana 2）、`gemini-3.1-flash-lite-image`、`gemini-3-pro-image`（Nano Banana Pro）；
>   Gemini 3 图像系列会按所选尺寸自动附带 `imageConfig.imageSize`（512/1K/2K/4K）。
>   视频选协议「视频 · Google Veo」、Base URL 填
>   `https://generativelanguage.googleapis.com`，模型如 `veo-3.1-generate-preview`
>   （Google 已把 Gemini API 的 Veo 3.1 preview 系列列入迁移计划，若账号只提供
>   `gemini-omni-*` 等新视频接口，需等待平台后续适配）。
>
> **工具调用（Tool Calls）**：DeepSeek V4、MiniMax M4/M3、Agnes 3.0 都支持函数调用。
> 平台对 OpenAI 格式的 `tools` 字段原样转发；Claude Code / Codex 等客户端的工具流
> 通过 `/v1/messages`、`/v1/responses` 原生透传，不需要额外开关。

**协议格式怎么选（最常用的几种）**：

| 你的模型 | 选哪项 |
|---|---|
| 普通对话模型（DeepSeek / 通义 / Kimi / GPT / MiniMax / Agnes / Gemini 等） | 「OpenAI 兼容格式」（默认，最常用；Gemini Base URL 填 `/v1beta/openai` 或 `/v1beta`/根地址） |
| Claude 系列，或中转站说"仅限 Claude Code"；DeepSeek / MiniMax / Agnes 的 Anthropic 端点 | 「Anthropic 兼容格式」 |
| 商汤 SenseNova 等 Responses 端点 | 「OpenAI Responses API」（见 3.4） |
| 文生图（DALL·E / gpt-image / Nano Banana / Grok / MiniMax-H3-Image / Agnes Image 等） | 图像类别下对应的厂商项；Gemini 官方直连选「Google Gemini 原生」 |
| 生成视频（Sora / 可灵 / Seedance / 海螺 / MiniMax H3 / Agnes Video 2.5 / Veo 等） | 视频类别下对应的厂商项；Gemini Veo 官方直连选「Google Veo」 |
| 语音识别 / 语音合成（腾讯 / 阿里 / 字节 / 讯飞 / MiniMax / DeepSeek） | 音频类别下对应的厂商项（见 3.5） |

**中转站排障小抄**：测试失败时平台会自动换个协议再试一遍并给出建议文字；
中转站提示"仅限 Claude Code / Codex 使用"或返回 403 时，编辑模型 →「客户端标识」选
「Claude Code 专用渠道」或「Codex 专用渠道」即可。

### 3.3.1 两个厂商提供同名模型，怎么区分？（V6.0 新增）

平台内「模型 ID」必须唯一，但**发给上游的模型名**可以和它不同，靠「上游模型 ID」解耦：

| 字段 | 填什么 | 作用 |
|---|---|---|
| 模型 ID | 平台内唯一别名，如 `deepseek-v3@厂商A`、`deepseek-v3@厂商B` | 学生端选择、用量统计、缓存按它区分 |
| 上游模型 ID | 厂商文档里的真实模型名，如 `deepseek-v3` | 实际发给上游 `model` 字段的值 |
| 显示名称 | 学生看到的名称，如 `DeepSeek V3（厂商A）` | 建议带上厂商后缀，避免学生选错 |
| 厂商 / 提供商 | `厂商A`、`厂商B` | 学生端模型卡片会显示厂商 |

示例：两家厂商都提供 `deepseek-v3`：

1. 第一条：模型 ID `deepseek-v3@A`，上游模型 ID `deepseek-v3`，显示名称 `DeepSeek V3（A 家）`；
2. 第二条：模型 ID `deepseek-v3@B`，上游模型 ID `deepseek-v3`，显示名称 `DeepSeek V3（B 家）`；
3. 各自在「API 配置」里填自己的 Base URL 和密钥，分别启用。

学生端模型卡片会显示「显示名称 + 厂商 +（若与平台 ID 不同）上游模型名」，同名模型不再混淆。

> 注意：自动同步按「模型 ID」去重。如果你要分别从两家厂商同步同名模型，请先把第一家的
> 模型 ID 改成别名（如 `deepseek-v3@A`，上游模型 ID 填 `deepseek-v3`），再同步第二家；
> 否则第二次同步会更新同一条记录，而不是新增一条。

### 3.4 三个"疑难杂症"专用开关（V5.3 起支持）

**① 商汤 SenseNova 等 Responses 全兼容端点**
编辑模型：「API 协议格式」选 **OpenAI Responses API**，「自定义 Base URL」填
`https://token.sensenova.cn/v1/responses`（或者只填 `https://token.sensenova.cn/v1`，
平台自动补上 `/responses`）。保存 → 启用 → 点「测试」，显示连通正常即可用。

**② 报错"1m上下文已经全量可用，请启用上下文后重试"**
这是部分 Claude 中转站的要求：编辑该模型 → 勾选 **「启用 1M 上下文」** → 保存。
勾上后平台会自动在请求里带上所需的 beta 标识，这个报错就消失了。

**③ 填的地址总被自动加尾巴？用「完整URL」开关**
默认情况下，平台会"猜"你的地址并自动补 `/v1/chat/completions` 这类后缀；
如果你填的就是**完整地址**（连 `/responses`、`/audio/speech` 都写全了），
勾选 **「完整URL」**，平台就原样使用、一个字不加。
（搞不清就两种都试：先不勾测一次，不行再勾上测一次，看哪次「测试」通过。）

### 3.5 语音识别 / 语音合成模型怎么配（V5.3 起支持，V6.0 增加 MiniMax / DeepSeek）

在「模型管理」添加模型，模型类型选「音频」，协议格式选对应厂商（如「腾讯云一句话识别」
「讯飞在线语音合成」「MiniMax 语音合成」「DeepSeek 语音合成」）。
**腾讯/火山/讯飞需在 API Key 一栏填 JSON 格式的凭证**（复制下面模板，把点号换成真值）：

| 厂商 | API Key 里填 | 自定义 Base URL |
|---|---|---|
| 腾讯云 | `{"secret_id":"AKID...","secret_key":"..."}` | 留空 |
| 火山引擎（字节） | `{"app_id":"...","access_token":"..."}` | 留空 |
| 讯飞 | `{"app_id":"...","api_key":"...","api_secret":"..."}` | 留空 |
| 阿里百炼 / OpenAI 兼容 | 直接填普通密钥（`sk-...` 那种） | 留空或填服务商地址 |
| MiniMax | 直接填 MiniMax API Key | `https://api.minimax.cn/v1` |
| DeepSeek | 直接填 DeepSeek API Key | `https://api.deepseek.com` |

各厂商限制（平台会提前校验并给出中文提示）：

| 协议 | 支持格式 | 大小/时长 |
|---|---|---|
| MiniMax 识别（asr-1.0） | wav/mp3/m4a/aac/flac/opus/ogg | ≤50MB、≤500 秒 |
| MiniMax 合成（speech-2.8-hd） | mp3/wav/pcm | 单次文本 ≤5000 字符（平台限制） |
| DeepSeek 识别 | 16 位 PCM WAV / Ogg Opus | ≤8MB、≤120 秒 |
| DeepSeek 合成 | WAV / PCM（不支持 MP3） | 单次 ≤10000 计费字符 |

学生端「音频」页会自动出现"上传录音识别"或"文字合成语音"的界面。

---

## 第四部分：教师日常操作

### 4.1 建班级、加学生（三步）

1. 「班级管理」→ 新建班级（填名称、年级）
2. 「学生与邀请码」→ **导入名单**（下载模板，按 学号 / 姓名 / 班级 / 年级 四列填好上传）→ 生成邀请码
3. 把每个学生对应的**学号 + 邀请码**发给他们 → 学生登录页输入这两样就能进

### 4.2 布置作业与批改

- 「作业管理」→ 新建：设接收班级、截止时间、附件/模板 → 发布
- 学生提交后，在「作业管理 → 提交」里：人工打分，或点「AI 评分」让 AI 先批一遍（批改用的模型可在面板里选）
- 成绩支持 Excel 导出；填空题可按预设答案自动批改
- **题图**：编辑作业时上传图片附件 → 点附件旁「插入题目」，学生点「📖 查看题目」即可看到；
  主观题、填空题都支持，发布后图片也会复制到学生作业文件夹
- **Python 题库不会写？** 打开 `docs/出题指南/Python出题指南.md`，里面有两类题型的写法说明；
  也可以直接把 `docs/出题指南/Python样题导入包.zip` 导入作业管理，改一改就能用
- **学生自主练习**：学生端左侧「🧪 Python 题库」内置 123 道真题（含图片），可在线运行、查看答案；点击运行会弹出真实执行流程图（逐行高亮 + 变量快照）。V6.4 起题库支持难度分层（基础/进阶/挑战）、知识点图谱、提交自测、错题本与学习看板；代码完整且静态分析无法生成流程图时会尝试 AI 辅助绘制；代码仍含 ①②③/____ 占位符、只有注释或存在语法错误/不完整时会直接提示，不调用模型。AI 编程模式 Notebook 每个代码块也有「🧩 流程图」按钮；教师批改作业时可点「🧩 流程图」在不关闭批改面板的情况下查看学生代码执行流程
- **题库学情**：左侧「🧪 题库学情」按班级/时间查看学生练习人次、知识点掌握度、难度分层进度、错题最多题目和学生错题本/练习留痕（V6.4 新增）。
- **从题库布置作业**：作业管理 →「📚 从题库布置作业」，按题号/知识点/难度勾选，公式图/表格自动带入；
  默认 2 空 5/5、3 空 3/3/4、4 空 2.5×4，其它空数均分 10 分，生成前可逐题逐空修改；
  学生「我的作业」只看到老师挑选的正式任务，题库继续用于自主练习

### 4.3 考勤（按"轮次"记）

- 「考勤记录」→ 选班级、选时长（1～720 分钟）→ 手动开始一轮考勤
- 同一天可以开多轮（新开一轮会先结束同班的上一轮）
- 考勤期间学生**登录或保持在线**即算出勤；结束时统一统计缺勤
  （正在进行的轮次里，还没来的学生不算缺勤，结束后才判）
- 出勤明细可**按单轮**或**按班级+时间**导出 Excel；明细默认按 IP 排序，也可按机器名排序
- 「清除」某一轮后，不会再把该轮重建成缺勤

### 4.4 其他常用功能一览

| 功能 | 一句话用法 |
|---|---|
| **网盘管理** | 每个学生一个网盘；可限制配额（默认 50MB）、一键"下发文件"给全班、在线预览 |
| **用量统计** | 总览与统计页：按班级/学生/模型看 Token 消耗与费用，可导出 Excel |
| **对话记录** | 学生与 AI 的每一轮对话（含失败的）都能查、能导出 |
| **次数重置** | 学生"每小时次数"用完了：学生列表行内「重置次数」，或勾选后「批量重置AI次数」，立即可用 |
| **登录管理** | 学生列表能看到在线/离线与登录 IP、机器名；「重置登录」可强制释放占用 |
| **协作** | 「协作管理」可开关学生的实时协作编程 |

### 4.5 内容过滤（默认不拦截；需要时自行开启）

- 安装包默认使用**空规则字典**（不拦任何内容），学生提问不会被过滤。
- 想开启拦截：后台「系统配置 → 🛡️ 屏蔽词字典」→ 先点 **「📄 下载 TXT 模板」**
  或 **「📄 下载 JSON 模板」**，按模板填写词表 → 点「上传自定义字典」，**上传立即生效**；
  支持两种文件：① 简单 TXT（每行一个词，`#` 开头为注释）；
  ② 完整 JSON 字典（可分别设置对话/媒体规则、正则、提示语）。
- 随时点「恢复默认字典」回退到"不拦截"状态。
- 模板文件也在安装目录 `docs/屏蔽词字典模板.txt` 与 `docs/屏蔽词字典模板.json`。

---

## 第五部分：学生怎么用（可以把这段直接发给学生）

**登录**：浏览器打开老师给的网址 → 输入**学号**和老师发的**邀请码** → 进入。

**左边选功能，五个模式**：

| 模式 | 干什么 |
|---|---|
| 💬 对话 | 选一个模型，直接提问（回答会一个字一个字出现） |
| 💻 编程 | 网页里写 Python 直接运行（在隔离环境里跑），还有 Notebook 和多人在线代码 |
| 🎨 图片 | 输入一句话生成图片 |
| 🎬 视频 | 输入一句话生成短视频（一般要等几十秒到几分钟） |
| 🎵 音频 | 生成音乐；也能**上传录音变文字**、**文字变语音**（取决于老师启用了哪些模型） |

**网盘**：「我的网盘」里上传下载文件、在线看文档。
注意：AI 生成的文件（图片/音频等）**2 小时后会自动清理**，重要的请"移动"到自己建的文件夹。

**登录小规则**：同一个学号默认只能在一台电脑登录。换电脑时如果提示"已在其他机器登录"：
在原电脑点「退出」，或让老师点「重置登录」；原电脑关机/断网约 10 分钟后也会自动释放。

**高级玩法（老师可以教给有兴趣的学生）**：学生端页面底部有「如何使用」，里面有
学生自己的 API Key 和接口地址，可以填进 Cursor / ChatBox / Cherry Studio 等任何
OpenAI 兼容客户端（相当于把平台当"个人 AI 网关"用）；也有 Claude Code 和 Codex 的配置示例。

---

## 第六部分：日常维护与排障

### 6.1 备份（强烈建议每天一次）

**做什么**：双击 `C:\AITP\deploy\backup_mongodb.bat`。

**它会做**：每次备份生成一个时间戳目录 `deploy\backups\<时间戳>\`，其中：
数据库导出在 `mongo_<时间戳>\`（真正的库文件在 `mongo_<时间戳>\ai_classroom\`）；
`data\`（学生网盘、作业附件）打包为 `data_<时间戳>.zip`。自动只保留最近 30 天。

**想每天自动备份**（以管理员身份运行一次 PowerShell，以后每天凌晨 2:30 自动跑）：

```powershell
schtasks /create /tn "AITP-Backup" /tr "C:\AITP\deploy\backup_mongodb.bat" /sc daily /st 02:30 /ru SYSTEM
```

**万一要换新机器（恢复）**：
装好 MongoDB → `mongorestore --db ai_classroom "C:\AITP\deploy\backups\<时间戳>\mongo_<时间戳>\ai_classroom"` →
把 `data_<日期>.zip` 解压覆盖到新项目的 `data\` 目录 → 复制 `deploy\.env` 过去
（**必须带 SECRET_KEY**，否则所有人登录状态失效）→ 重启服务。

### 6.2 忘记管理员密码

以管理员身份打开命令行（PowerShell），两条命令：

```powershell
cd C:\AITP\backend
C:\AITP\venv\Scripts\python.exe reset_admin_password.py
```

按提示输入两次新密码即可。会自动让所有旧登录失效。**不需要停服务。**
（⚠️ 一定用 `C:\AITP\venv\` 里的 python，用系统 python 会报缺模块。）

### 6.3 升级到新版本（一页流）

```text
1. 先备份一次（backup_mongodb.bat）——留一份能回滚的
2. 记录当前版本号（看后台页面最下方的页脚版本）
3. 停止服务：新版安装器会自动停止旧服务并等待 nssm.exe 释放后再覆盖文件
   （不会弹出“无法打开 C:\AITP\nssm.exe 进行写入”提示）；如担心旧服务卡住，
   也可先在 services.msc 停"AI-Teaching-Backend"
4. 运行新版 Setup.exe，装到同一个目录 C:\AITP
   （安装器会保留 deploy\.env 和 data\，不会丢配置和数据）
5. 对比 backend\.env.example，看 .env 有没有新增的键——只补缺的，别整体覆盖
6. 安装器会自动注册并启动服务，登录后台验证：学生列表 → 作业 → 用量统计
```

> **升级后两大常见坑**：
> ① 浏览器看到旧页面 → 按 `Ctrl+F5` 强制刷新；
> ② 服务没重启 → 新代码不生效，升级后**必须重启服务**。
>
> **升级补充说明**：覆盖安装不会删除旧文件——新版已删除的旧文档会继续留在
> `C:\AITP\docs`。升级前可先删除整个 `docs` 目录（配置在 `deploy`、数据在 `data`，
> 都不受影响，新安装包会重新写入 docs）。
> **卸载说明**：卸载会删除 `deploy` 中的密钥与证书，但**保留** `data\` 与
> `deploy\backups`（数据库备份）。如需彻底清除请手动删除整个安装目录。

### 6.4 常见问题速查表（按"现象"找）

| 现象 | 怎么处理 |
|---|---|
| 浏览器打不开页面 | 先分清是谁没跑：`services.msc` 里应有 **AI-Teaching-Backend**、MongoDB（和 Nginx，如果装了）三个服务。缺后端 → 以管理员身份重新运行 `C:\AITP\install-service.bat`（失败原因见 `C:\AITP\logs\install-service.log`）。服务在跑还打不开 → 看 `C:\AITP\logs\stderr.log` 和 `app.log`；再检查防火墙（下一条） |
| 别的电脑访问不了服务器 | 放行端口：`netsh advfirewall firewall add rule name="AITP 8000" dir=in action=allow protocol=TCP localport=8000` |
| 学生说"模型不可用 / 未授权" | 该模型没启用：模型管理里勾选 →「批量启用」 |
| 学生说"上游 API 权限不足 / Key 无效" | 主 Key 是否填对、是否欠费；自定义模型的 Key 是不是该站点的真 Key（最常见是粘贴少了字符） |
| 学生对话一直"思考中" | 先让学生强刷页面；还卡 → 重启后端服务（多半是旧进程） |
| 管理员端在线预览打不开 | ① `Ctrl+F5` 强刷后按 F12 看 app.js 是否带 `?v=` 版本戳；② 「系统配置」里**"公开 Base URL"留空**（自动跟随当前访问地址），不要填旧 IP |
| 备份盘满了 | 脚本只保留 30 天；还不够就把备份目录挪到大容量盘或定期清理 |
| 后台总览出现红条"代码沙箱无 OS 级隔离" | 说明后端不是以服务方式运行（如用了 start.bat）。教学局域网可接受；暴露公网请改用 Docker 部署（见 7.4） |

---

## 第七部分：正式生产部署（可选进阶，试玩可以跳过）

### 7.1 用 nginx 当统一入口（网址更干净、更快）

**做什么**：

1. 把 `docs\AI-Teaching-Platform-nossl.conf`（HTTP）复制到 `C:\nginx\conf\`；
2. 用记事本打开它，改这几处：
   - `listen 80`（被占用就保持模板的 8080）；
   - **所有** `C:/AITP/frontend` 出现的地方（模板中共 4 处：alias 2 处 + root 2 处；
     默认安装到 `C:\AITP` 时无需修改）；
   - `server_name _`（改成你的内网 IP 或域名）；
3. 在主配置 `nginx.conf` 的 http 大括号里加一行 `include conf/AI-Teaching-Platform-nossl.conf;`
4. 启动：

```powershell
C:\nginx\nginx.exe -t          # 检查配置：显示 ok 才能继续
C:\nginx\nginx.exe             # 启动 nginx
C:\nginx\nginx.exe -s reload   # 以后改了配置，用这个重载
```

**正常现象**：浏览器打开 `http://服务器IP/` 出现登录页（不带 :8000）。

**别忘了放行防火墙端口**（管理员 PowerShell，80 与模板默认的 8080 二选一按实际）：

```powershell
netsh advfirewall firewall add rule name="AITP web" dir=in action=allow protocol=TCP localport=80
# 用 8080 时：localport=8080
```

### 7.2 给网站加 HTTPS（有公网域名再考虑）

1. 弄到证书文件（`fullchain.pem` 和 `privkey.pem`），放在 `C:\nginx\ssl\`；
2. 改用 `docs\AI-Teaching-Platform-ssl.conf` 模板（改法和上面一样，再加证书路径）；
3. `deploy\.env` 里补两行——同源部署（nginx 托管前端 + 后端，浏览器只访问一个域名）
   时 `ALLOWED_ORIGINS` 留空即可（最严格）；仅前后端不同源时才需填写白名单：

```env
PUBLIC_BASE_URL=https://你的域名
ALLOWED_ORIGINS=
```

4. 防火墙放行 443：`netsh advfirewall firewall add rule name="HTTPS" dir=in action=allow protocol=TCP localport=443`。
   ⚠️ 局域网/自签证书**不要**启用模板里注释掉的 HSTS（启用后浏览器会强制 HTTPS，很难撤销）。

### 7.3 学生人数多，要不要多开进程？（记住 3 行就够了）

```text
默认：1 个进程（worker），什么都能用，不需要 Redis，一个教室绰绰有余。
开了"协作编程"、没装 Redis：老老实实 1 个进程（协作状态不跨进程）。
装了 Redis（可用 Memurai，装好自动运行）+ 开协作：可以开 2~6 个进程。
```

多开时的两个注意：① 命令行 `--workers 4` 和 `.env` 里的 `WEB_CONCURRENCY=4` **必须填同一个数**；
② 改进程数要在没人用的时候做，改完重启服务。

服务方式（NSSM）下就这么设（管理员 PowerShell 执行，然后重启服务）：

```powershell
C:\AITP\nssm.exe set AI-Teaching-Backend AppEnvironmentExtra "COLLAB_MODE=multi" "WEB_CONCURRENCY=4"
```

### 7.4 Docker 方式（不想手动装 MongoDB / nginx 的话）

在项目根目录执行（需要先装好 Docker Desktop）：

```powershell
New-Item -ItemType Directory -Force deploy, deploy\certs | Out-Null
copy backend\.env.example deploy\.env
python backend\ensure_env_secrets.py --allow-unconfigured-upstream
# ↑ 自动生成随机密钥（不改你已填的值）；上游 Key 可以以后再配
docker compose --env-file deploy\.env up -d --build
```

浏览器打开 `http://服务器IP/` 即用。Docker 版自带**容器沙箱**（学生代码隔离最彻底，公网部署推荐）。
HTTPS：证书放 `deploy\certs\`、`.env` 里填 `PUBLIC_BASE_URL=https://域名`，然后加
`-f docker-compose.https.yml` 再执行上面最后一条命令。
要 Redis 多进程：先把 `deploy\.env` 里的 `REDIS_ENABLED=1`（默认 0，不改则仍用本地缓存），
再执行 `docker compose --profile redis --env-file deploy\.env up -d`。

**Docker 备份**：数据在命名卷里，用项目自带的 `deploy/backup_mongodb.sh`（Docker 模式）
或 `docker exec` 进入容器执行 `mongodump`；学生网盘卷同样要单独备份。

### 7.5 预压缩静态资源（可选，让网页第一次打开更快）

nginx 模板开启了 `gzip_static`：如果 `frontend\` 下存在同名 `.gz` 文件就直接发预压缩版，
没有就自动回退，不影响使用。想启用，在项目根目录用 PowerShell 跑一次
（每次更新前端文件后重跑）：

```powershell
Get-ChildItem -Path frontend -Recurse -Include *.js,*.css,*.mjs,*.svg,*.json,*.html,*.txt |
  Where-Object { $_.Length -gt 512 } | ForEach-Object {
    $out = "$($_.FullName).gz"
    $in  = [IO.File]::OpenRead($_.FullName)
    $os  = [IO.File]::Create($out)
    $gz  = New-Object IO.Compression.GzipStream($os, [IO.Compression.CompressionLevel]::Optimal)
    $in.CopyTo($gz); $gz.Dispose(); $os.Dispose(); $in.Dispose()
  }
```

Linux / 信创等价命令：
`sudo find frontend -type f \( -name '*.js' -o -name '*.css' -o -name '*.json' -o -name '*.html' \) -size +512c -exec gzip -kf9 {} +`

### 7.6 安全清单（正式环境必读）

- 后台改掉初始管理员密码（3.1）；
- MongoDB 不要暴露公网（保持只监听本机）；
- `deploy\.env` 权限已自动收紧，**不要**把它复制到共享目录或聊天软件里；如果被改宽了，
  手动收紧（命令里的两个 SID 代表 SYSTEM 和 Administrators，**必须保留**——只授权当前用户
  会导致服务账户（LocalSystem）重启后读不到配置）：

```powershell
icacls "deploy\.env" /inheritance:r /grant:r "*S-1-5-18:(R,W)" "*S-1-5-32-544:(R,W)" /remove Everyone /remove Users
```

- 学生毕业/换班后：删除学生（虚拟 Key 会被自动清理）、必要时用后台「吊销令牌」；
- 前端的对外地址以 `PUBLIC_BASE_URL` 为准，同源部署留空最安全；
- 永远不要设置 `AITP_ALLOW_INSECURE_LAUNCH` 环境变量（那是跳过安全检查的后门，安装脚本都不会写它）。

### 7.7 自检：我装的是不是 V6.4.1 最新版？

浏览器打开后台，看**页面最下方的页脚**应显示 `v6.4.1`；
开发者还可以确认前端入口资源戳为 `20261215e`（F12 → Network → 看 `app.js?v=20261215e`）。
注意：生产机上的 `C:\AITP` 和源码目录是两份东西，改了源码 ≠ 已完成部署，升级必须走 6.3 的流程。

---

## 第八部分：附录

### 附录 A：`deploy\.env` 常用项速查

> 完整模板在 `backend\.env.example`。改完 `.env` 的多数项要**重启服务**才生效。

| 键 | 要填吗 | 说明 |
|---|---|---|
| `MASTER_API_KEY` | AI 功能需要（可晚点填） | 上游 AI 密钥；可先启动、登录后台再配 |
| `AGGREGATOR_BASE_URL` | ✅ | 上游服务网址；各类型模型还可单独设 CHAT/CODE/IMAGE/VIDEO/AUDIO_BASE_URL（留空=用总地址） |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | ✅ | 管理员账号（安装包已自动生成，见 `deploy\admin_credentials.txt`） |
| `SECRET_KEY` | ✅ | 登录令牌签名密钥（≥32 字符，安装包已生成） |
| `ENV` | 建议 | 正式环境填 `production`；`development` 会放开跨域，别在校园环境用 |
| `PUBLIC_BASE_URL` | 选填 | 对外的访问地址；**同源部署建议留空**（自动跟随访问地址） |
| `ALLOWED_ORIGINS` | 选填 | 跨域白名单；同源部署留空（最严格） |
| `DATABASE_URL` | 选填 | 默认 `mongodb://localhost:27017` |
| `SINGLE_DEVICE_LOGIN` | 选填 | `1`（默认）同一学号禁止两台机器同时登录 |
| `SESSION_IDLE_MINUTES` | 选填 | 断网/关机后多久自动释放登录（默认 10 分钟） |
| `ONE_STUDENT_PER_DEVICE` | 选填 | `1`（默认）同一台机器同时只允许一个学生账号 |
| `UPSTREAM_CLIENT_PROFILE` | 选填 | 全局的"客户端标识"（`claude_code` / `codex`）；个别中转站要求时才需设置，模型级可单独覆盖 |

**启动会检查的硬性要求**：`ADMIN_PASSWORD` ≥12 字符、`SECRET_KEY` ≥32 字符，
且不能是模板里的示例值（防止"抄模板上线"）。

### 附录 B：代码沙箱（一句话版）

- 学生代码跑在隔离环境里：Docker 部署 = 容器隔离（最安全，学生代码上不了网）；
  Windows 服务部署 = 低权限账户隔离（**前提是以 Windows 服务方式运行**，见 2.3）。
- **验证当前是否 OS 级隔离**：后台「总览」页**没有**红条"代码沙箱无 OS 级隔离"就是生效；
  有红条说明在"进程内防护"降级模式（通常是用了 start.bat 而不是 install-service.bat 注册服务）。
- 双击 start.bat 运行时会降级为"进程内防护"（后台会出现红条）——局域网教学可接受，
  **要暴露公网请用 Docker 部署**。

### 附录 C：目录与端口速查

```text
C:\AITP\
├── backend\   后端程序（日志在 C:\AITP\logs\app.log，自动轮转）
├── frontend\  前端网页
├── deploy\    配置与备份：.env、admin_credentials.txt、backup_mongodb.bat、
│              certs\（证书）、backups\（备份产物）
├── venv\      Python 运行环境
└── data\      学生网盘与作业附件（备份时必须一起备份！）
```

端口：8000 = 后端（内网直连调试用）；80/8080 = nginx（正式入口）；443 = HTTPS；27017 = MongoDB（仅本机）。
`/api/health` = 健康检查。

### 附录 D：时钟与日志

- 业务时间用中国标准时间：Windows 服务器把系统时区设成 `(UTC+08:00) 北京` 即可；Docker 版已内置。
- 日志在哪：程序日志 `C:\AITP\logs\app.log`；服务注册/沙箱初始化日志在同目录
  `install-service.log` / `sandbox-setup.log` / `stderr.log`；nginx 日志在 `C:\nginx\logs\`。
