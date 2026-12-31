# task-ai-agent

一个跑在本机的命令行 AI agent。**主 agent 跟你对话、派活、验收;子 agent 埋头干活、
把结论交回来。** 两边都能在沙箱里跑代码、能按需加载技能、能跨会话记事。
模型后端走 DeepSeek(OpenAI 兼容协议),默认 `deepseek-flash`。

它和「给对话框套一层壳」的 CLI agent 差别主要在**成本**和**隔离**这两件事上:

- **成本**:子 agent 有**自己独立的上下文和账号** —— 一次安全审计读几十个文件的过程
  (动辄十几万 token)不会堆进主 agent 的记忆,只回一段结构化结论。提示词按共享程度排布,
  主 agent 和所有子 agent 逐字相同的那一段放在**最前面**,于是主 agent 的请求顺手就把
  cache 给后面的子 agent 预热了(实测子 agent 缓存命中率 95%+);上下文到 80% 自动压缩,
  压缩请求特意复用原对话前缀,好让整段历史仍按缓存价计费。
- **隔离**:三层,由强到弱 —— 一次性 **Docker 容器**(默认的 `run_python` / `run_command`)、
  **独立内核的 Alpine 虚拟机**(`vm_*`,可选)、以及**工作区**本身。子 agent 的写权限按目录
  划,在容器里由**挂载**强制(授权之外的部分挂成只读),不是靠它自觉。

## 目录

- [特性](#特性)
- [快速开始](#快速开始)
- [目录结构](#目录结构)
- [它怎么工作](#它怎么工作)
- [工具](#工具50-个)
- [技能](#技能9-个)
- [终端指令](#终端指令)
- [配置](#配置)
- [测试](#测试)
- [虚拟机(可选)](#虚拟机可选)
- [安全边界与已知风险](#安全边界与已知风险)
- [已知限制](#已知限制)

## 特性

| | |
| --- | --- |
| **子 agent 编排** | 派活(`dispatch_task`)、挂起提问(`suspend`)、验收 / 打回 / 续跑。每批可带缓存预热闸门;并发上限默认 10;子 agent 可按任务指定模型与思考强度(白名单/档位由配置决定,默认继承主 agent);交接报告附授权写范围内的文件变动核对(新增/修改/删除文件与目录、大小、行数、sha256、基线时刻) |
| **三层沙箱** | Docker 容器(默认)、QEMU/Alpine 虚拟机(按需)、工作区；VM 里还有 vmserver 提供命令执行与端口转发 |
| **技能系统** | 三级加载:元数据常驻、正文按需、资源用到才读。技能再多也只按每个约 100 词占常驻空间 |
| **长期记忆** | `<工作区>/.agent/memory.md`。新会话把它冻结成对话的第一条消息(之后不再改动);之后记忆变了,只在历史末尾追加一条**最新全量**通知,历史里那份标明已过期。agent 会自己判断该记什么 |
| **会话** | 每段会话有自己的对话历史**和自己的虚拟机磁盘**,互不干扰;可切换、可恢复;首轮自动生成标题 |
| **成本可见** | `/tokens` 看上下文 / 本轮 / 本会话三段用量与缓存命中,主会话的账落盘、重启仍接得上;子 agent 的账单独记,`/subtasks` 末尾给本会话合计 |
| **能改文件** | 行区间读取、行级编辑、写作前有体积护栏、删除进回收站可还原 |
| **能看屏幕** | 截图、点击、键入、拖拽(直接作用于真实桌面,默认最克制的一类) |
| **浏览器** | `browser`:用系统已安装的 Chrome/Edge + 独立 profile,操作真实网页(SPA/登录后/填表);文本快照 + ref,不把整页 HTML 塞进上下文;`file://` 与内网默认拦 |
| **宿主机命令** | `host_shell`(默认 manual 逐条确认):授权目录 + 静态规则 + AI 审查 + 审计;自动模式拒绝时不阻塞;后台常驻命令有生命周期与完成通知 |
| **联网** | 默认走 DeepSeek 官方 Search / Fetch(网页转结构化 Markdown,官方不可用时回退本地抓取);第三方搜索/抓取作为可配置替代;另有下载、git |

## 快速开始

**环境要求**

| | |
| --- | --- |
| 操作系统 | **Windows**。桌面类工具基于 pyautogui、启动脚本是 `.bat`;其余部分理论上跨平台,但没在别的系统上验过 |
| Python | **3.10+**(开发与测试环境 3.10.7) |
| Docker | 容器工具(`run_python` / `run_command`)需要 Docker Desktop 在跑。**没装也能用**,只是这两个工具会直接报错,其余功能不受影响 |
| DeepSeek key | 必填。缺了启动即报错 |
| QEMU + 镜像 | 可选,只有 `vm_*` 那组工具需要 —— 见[虚拟机(可选)](#虚拟机可选) |
| 浏览器 | `browser` 工具直接用系统已安装的 Chrome(找不到则 Edge),**不需要** `playwright install` 下载内核;都没装时只有这一个工具会报错 |

**安装**

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

然后编辑 `.env`,至少填上:

```
DEEPSEEK_API_KEY=sk-xxxxxxxx
MAX_CONTEXT_TOKENS=1000000      # 可选但建议:DeepSeek 现在的模型都是 1M
                                # 不设的话按代码里的默认值 128000,会更早触发压缩
```

**运行**

```bat
agent.bat
:: 等价于
.venv\Scripts\python.exe agent.py
```

启动后会:接回这个工作区**最后跑过的那段会话**(首次运行则新建一段),把最近几条对话回显
出来,然后等你输入。固定输入行模式下回车提交(粘贴的多行会作为一条消息);逐行模式下
空行提交。直接敲 `/` 开头的是终端指令;`!命令` 在工作区执行本机 shell 并把命令和输出交给 AI,
`!!命令` 只在本机执行、不交给 AI。

真终端默认用 prompt_toolkit 输入行:回车提交;Shift+Enter / Ctrl+Enter 换行(多行编辑区),
粘贴的多行原样保留。跑一轮的时候也能直接打字(消息在下一个安全点送进对话),工具进度和
正文字数显示在输入行右侧,完整正文在轮末一次性渲染成 Markdown;Ctrl+C 只打断当前一轮,
退出仍用 `/exit`。空回车直接忽略,不会多开一行;模型在跑时输入的真实内容照常提交,
并保留在 `你 > ...` 行里,轮末不再重开输入框。它**不是全屏 TUI**:输出仍进原生
scrollback,输入行会随输出重绘,不是固定占住屏幕底部的面板(这是 prompt_toolkit
`PromptSession` 的边界)。
管道 / 重定向 / 测试会自动退回逐行模式(那种模式下是工具行原地刷新、正文边到边流式);
也可以用 `AGENT_TUI=0` 强制逐行。用 `/verbose` 调屏幕上刷多少。

## 目录结构

```
agent/                  agent 本体(包)
  cli.py                终端入口:输入循环、指令分发、启动恢复
  loop.py               主循环:模型 ↔ 工具 往返;上下文压缩
  llm.py                流式调用 + 用量统计(含缓存命中)
  ui.py                 终端原地刷新:工具进度行、流式正文、参数截断
  tui.py                常驻输入行:prompt_toolkit 输入框 + 一轮放工作线程 + 跨线程取消
  ctx.py                每个 agent 自己的状态(ContextVar 隔离)+ 权限范围 FsGrant
  core.py               路径、常量、模型客户端、容器与工作区
  session.py            会话持久化(逐行追加的 .jsonl)
  ops.py                操作审计:AI 动过哪些文件,记进 sessions/<会话>/ops.jsonl
  snapshot.py           每轮快照:轮前基线 + 轮后状态,存会话目录自己的影子 git 仓库
  tasks.py              子 agent:派活、挂起、验收、用量累加
  skills.py             技能发现与三级加载
  prompts.py            提示词装载(变量替换不做 str.format)
  tools/                54 个工具,一个领域一个文件
  hostguard/            宿主机命令的护栏:授权信封、静态规则、AI 审查、审计、后台任务生命周期
  commands/             终端指令(/tokens、/subtasks …)
prompts/                所有写给模型的文本,一个用途一个 .md
skills/                 技能(一个目录一份 SKILL.md)
tests/                  pytest
vmserver.py             guest 里的服务端:执行命令 + 按需代理端口
vm/                     QEMU 本体与虚拟机镜像(不进版本库)
workspace/              agent 的工作区(不进版本库)
sessions/               会话数据:对话历史 + 操作审计 + 每轮快照 + 每会话一块虚拟机磁盘(不进版本库)
.agent-state/            agent 的运行状态:容器的 pip 包库/缓存(不进版本库)
```

**运行状态出工作区,版本历史留在工作区。** 容器的 pip 包库和缓存是 agent 的实现细节,
放在 `.agent-state/<工作区>/pylibs`、`pip-cache`,挂进容器时叫 `/opt/agent/pylibs`
和 `/opt/agent/pip-cache`;整个状态根可用 `AGENT_STATE_DIR` 搬走。**容器内挂载点不能放在
`/workspace` 下** —— `/workspace` 是宿主工作区的 bind mount,Docker 为嵌套挂载建目标目录时,
会把 `.pylibs`/`.pip-cache` 直接建进用户工作区(2026-12-08 实测并修掉)。
状态按**工作区**分,不按会话 —— 包库和缓存跨 `/new`、`/switch` 复用,重装一遍没有意义。
**git 工具用的仍是工作区自己的仓库(`workspace/.git`)** —— 提交属于这个工作区,用户
(尤其把仓库当根目录时)要能看到、能接着用,另开一个隐藏仓库没有意义。每轮自动快照
是例外:它绝不写用户的仓库,影子仓库在会话目录里(见 `/snap`)。

仍是程序管理、且还在工作区里的只有:`.agent/memory.md`(长期记忆)、`.trash/`
(删除的文件,可还原,删东西时才建)、`.tmp/<会话>/<谁>/`(技能脚本的草稿纸,
7 天自动清)。`clones/` 只是技能脚本沿用的**惯例**目录,不再是固定位置 —— 克隆到
哪由 `git clone` 的目标参数决定,agent 不替用户占住任何目录。`.agent`/`.trash` 的
搬迁在下一步(会配套回收站和记忆的查看/编辑入口)。

## 它怎么工作

**一轮对话。** 用户输入 → 模型 → 若它要调工具就执行、把结果塞回历史 → 再问模型……
直到它不再要工具。主 agent 单轮上限 50 步(子 agent 60),触顶会被强制中止,所以提示词里
要求它「一次能拿全的信息别拆成好几趟」。

**子 agent 不是嵌套调用,是会话里独立、可恢复的单元。** 它有自己的一份上下文、自己的存储
(`sessions/<会话>/tasks/<任务号>/` 下完整落盘)、自己的 token 账号。它交回来的东西是**有限
且结构化**的:结论 / 产出 / 没做成的 / 存疑。**倒回整个上下文就等于白派了** —— 省上下文这件
事会在交回的那一刻全部还回去。

它要权限、或要用户拍板时,用 `suspend` **把自己停下**,把问题交给主 agent;主 agent 拿到
原话,能答就答、该问用户就问用户,然后 `resume_task` 让它带着原上下文接着干。干完由主 agent
`finish_task` 验收(accept / rework / stop)。

**提示词怎么排,直接决定缓存命中率。** 主 agent 和子 agent 的提示词前缀**逐字相同的那一段
放在最前面**(通用规则、工具指南),角色相关的放在后面。原因是前缀缓存按 512 token 的
「缓存单元」匹配:一旦中途分叉,后面全部失效。这么排之后,主 agent 的请求会替它后面派出去的
子 agent 预热同一段。同理,每个 agent 的提示词前缀是**只追加**的 —— 往里插内容会把后面整段
缓存打掉,所以连「本次是恢复的会话」这种提示也是追加在末尾,而不是塞进系统提示词。

**上下文压缩。** 到模型上限的 80% 自动压一次(也可手动 `/compact`):把较早的对话换成一份
摘要,开头几条 system(系统提示词)和最近几条消息保留不动;历史里那份冻结的长期记忆
被摘要掉时,会把最新记忆补回摘要之后。摘要之前先按本地
token 预算做确定性收缩(摘掉旧工具输出、截断超长消息,不调模型);模型摘要失败时用规则
摘要兜底 —— 历史里出现超大工具结果,也不会把会话卡在只能 `/new` 的地步。

**权限不是「能写 / 不能写」,是「能写哪儿」。** 几个子 agent 并排跑时改的是同一批文件,
给整片工作区写权限等于让它们互相踩 —— 而且踩了**不报错**,只是结果对不上、事后查不出是谁
改的。所以写范围要划开、几个并排的活不许重叠,重叠直接拒。删除**单独**一个开关(删掉的
东西改不回来,不该跟「写」共用权限)。范围之外它改不了:容器挂载与路径检查一起兜住。

## 工具(54 个)

`主+子` = 两种角色都能调;`仅主` = 只有主 agent 有(危险的、管终端的、管子 agent 的)。

| 领域 | 工具 |
| --- | --- |
| **文件** (11) | `read_file` `write_file` `append_file` `edit_lines` `insert_lines` `move_file` `list_files` `find_files` `grep_files` `get_current_directory` `get_current_time` |
| **容器** (2) | `run_python` `run_command` —— 一次性容器,执行完即销毁 |
| **宿主机** (2) | `host_shell`、`host_job`(仅主)—— 在宿主机上跑 PowerShell/bash;默认 manual(逐条确认),由 `/hostshell` 切换/关闭。后台常驻命令用 `background=true`,`host_job` 看输出/停止 |
| **虚拟机** (10) | `vm_start` `vm_status` `vm_run` `vm_push` `vm_pull` `vm_fetch` `vm_tcp` `vm_tunnel` `vm_tunnel_stop` `vm_ssh_login` |
| **子 agent** (5) | `dispatch_task` `task_status` `finish_task` `resume_task`(仅主)、`suspend`(仅子) |
| **回收站** (4) | `delete_file` `delete_dir` `restore_file` `purge_trash`(仅主) |
| **联网** (4) | `fetch_url`(阅读模式)`fetch_text`(原样)`web_search` `download` |
| **浏览器** (1) | `browser`(仅主)—— 用系统已装的 Chrome/Edge 操作真实网页;独立 profile;`open` `read` `snapshot` `pick` `eval` `click` `fill` `press` `scroll` `back` `tabs` `switch` `close_tab` `upload` `download` `screenshot` `close`;快照支持开放 shadow DOM 与跨域 iframe;`pick` 让用户在可见窗口点选元素并回传选择器/属性/HTML;`eval` 在页面主框架执行 JS(需 `confirm=true`,结果 JSON 化并限长) |
| **记忆** (2) | `remember` `read_memory`(仅主) |
| **桌面** (8) | `click` `type_text` `press_keys` `drag` `scroll` `move_mouse` `clear_marker` `read_clipboard`(全部仅主) |
| **图片与屏幕** (2) | `img`、`screen`(仅主) |
| **其它** (3) | `git`(仅主)、`check_markdown`、`load_skill` |

工具表是**全局固定**发给模型的;`仅主 / 仅子` 的判定发生在**调用时** —— 授权是动态的,
工具表不能是。

## 技能(10 个)

技能 = 按需加载的说明书。平时只在上下文里占一行元数据,判断用得上才 `load_skill` 把正文读进来。
目录本身**不在工作区里**,被只读挂载进容器,所以 agent 改不了它、也不会误当资料读。

| 技能 | 什么时候用 | 角色 |
| --- | --- | --- |
| `repo-security-audit` | 安全审计、漏洞扫描、利用链分析(Python/JS/Java/Go/PHP 有专项规则) | 子 |
| `code-quality-check` | 微观代码质量:复杂度、嵌套、命名、错误处理、资源管理、重复代码 | 子 |
| `code-risk-check` | 判断「跑起来会做什么」:行为清单 + 安全等级 L0~L4 + 类型标签 | 子 |
| `repo-structure-analysis` | 仓库结构:目录组织、模块划分、依赖方向、循环依赖、上帝模块 | 子 |
| `perf-review` | 性能专项审查:启动开销、路由、依赖注入/反射、数据访问、序列化、模板、IO、常驻复用 | 子 |
| `repo-architecture-design` | 架构设计 / 重新设计 / 重构方案(先跟用户对齐再出方案) | 主+子 |
| `architecture-migration` | 跨架构形态/技术栈/部署方式的迁移,出 Go/No-Go 与分阶段计划 | 主+子 |
| `code-deobfuscation` | 还原被混淆/加密的代码(JS / PHP / Lua),含 VM 内动态脱壳 | 子 |
| `task-orchestration` | 明显多步、步骤有先后依赖、可能跨多轮的任务 | 主 |
| `writing-skills` | 想新增/修改技能,或把一套固定流程沉淀下来复用 | 主 |

技能可以在 frontmatter 里声明 `requires`(硬依赖)和 `optional`(可选依赖),依赖项只认
`skill`(看技能目录在不在)和 `pip`(看有没有被 `pip --target` 装进 `/opt/agent/pylibs`)——
因为只有这两样能被**确切**回答「装没装」。

## 终端指令

### 本机命令快捷方式(! / !!)

输入行以 `!` 开头时,终端会直接在本机 shell(Windows PowerShell / Linux bash)执行命令,
工作目录固定为当前工作区:

- `!命令`:执行后把命令、工作目录、退出码、用时和输出(各流截到 1 万字符)作为一条 `[系统]`
  消息交给 AI,自动开一轮让它接着处理。输出可能来自外部文件/程序,已标明只作资料。
- `!!命令`:只在本机执行并显示结果,不交给 AI,也不会进入对话上下文。

这是**用户本人**敲的命令,不经过 `host_shell` 的授权信封/审查模式(`/hostshell off` 也不拦),
但仍使用 `host_shell` 同一套最小环境变量(不会把 KEY/TOKEN 之类传给子进程)。执行中按 Ctrl+C
会终止进程树。接管子 agent 时,`!` 的结果会插给那个子 agent;轮内敲的 `!` 和 `/` 指令一样排队等本轮结束。

| 指令 | 作用 |
| --- | --- |
| `/help [指令]` | 列出全部指令;带名字看那一条的详细用法 |
| `/tokens` | 上下文占用、本轮用量、本会话累计(含缓存命中)。累计账存在 `sessions/<会话>/usage.json`,重启后仍在;`/new` 会归零 |
| `/ops [条数\|路径片段\|all]` | 操作审计:本会话里 AI(含子 agent)动过哪些文件、成功与否。只记文件的读写删移(grep/find 这类批量遍历不记);账在 `sessions/<会话>/ops.jsonl`,工作区外,模型够不到。`/new` 之后默认只显示重置之后的记录,旧账不删(`/ops all` 看全部)。**这条指令不进模型的提示词** —— 它是用户自己核对用的 |
| `/snap [diff\|快照号\|all]` | 每轮快照:**本轮 AI 真动过文件才拍**(纯聊天轮零开销),拍进会话目录里的**影子 git 仓库**(`sessions/<会话>/shadow.git`,不碰你自己的 git;没装 git 自动停用)。每轮是一对:`before:` 轮前基线 + `after:` 轮后状态,**AI 碰过哪些文件 = 两张之间的 diff** —— 所以 `/snap <号>` 只列这些文件,恢复命令也只动这些文件(不会把你手改的东西一起抹掉);`/snap diff` 看快照之后又变了什么。`/new` 之后默认只列重置后的新快照,旧快照不删(`/snap all` 可看,旧快照号也能直接查/恢复)。同样不进模型的提示词 |
| `/pick` | 在 agent 已打开的浏览器窗口里手动点选一个元素(移动高亮、点击选中,页面 Esc / 固定输入行终端 Esc / Ctrl+C 取消);选中后元素旁弹出带焦点的页内编辑框,可输入说明后点「发送」/按 Ctrl+Enter(留空=只交元素,「取消」/Esc=放弃),元素信息和说明一起作为 `[系统]` 消息交给 AI;子框架内选中时改在终端询问说明。需浏览器已打开;`BROWSER_PICK_TIMEOUT` 调点选上限,`BROWSER_PICK_NOTE_TIMEOUT` 调编辑框等待上限 |
| `/subtasks [任务号] [enter\|kill\|log\|all\|off]` | 看子 agent 在干什么 / 接管它 / 叫停它;不带参数的清单末尾给本会话所有子 agent 的合计用量(含已关闭的) |
| `/sessions` | 列出这个工作区的全部会话:标题、最后使用时间、当前是哪个 |
| `/switch [会话id\|new]` | 切换会话(连带换它自己的虚拟机磁盘) |
| `/compact` | 手动压缩对话历史,释放上下文 |
| `/verbose [安静\|思考\|全部]` | 终端刷多少:思考正文、前置思考、工具参数。默认安静;不改功能,只改显示 |
| `/effort [档位]` | 查看或切换主 agent 的思考强度;档位随当前模型而定(默认模型支持 `none`/`low`/`high`/`max`,可用 `MODEL_EFFORTS` 按模型配置),立即生效,重启后回到 `.env` 的 `REASONING_EFFORT` |
| `/reset`(别名 `/new`) | 丢掉对话历史重新开始:对话、`/ops` 默认视图、`/snap` 默认视图一起从新对话算起(旧账和旧快照**不删**,`/ops all`、`/snap all` 仍可查)。工作区文件、记忆文件、VM 磁盘都不动;记忆每轮重读,改了文件下一轮就生效 |
| `/vmreset` | 重置虚拟机:删掉本会话的磁盘,用基础镜像重来(不可撤销) |
| `/exit`(别名 `/quit`) | 退出(裸敲 `exit` / `quit` 等价) |

## 配置

全部走 `.env`(或环境变量)。常用的:

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DEEPSEEK_API_KEY` | 必填 | API key |
| `MODEL` | `deepseek-flash` | 模型名 |
| `REASONING_EFFORT` | 空 | 主 agent 默认思考强度(DeepSeek 官方 `reasoning_effort` 取值:`none`/`low`/`high`/`max`,默认 `high`;留空 = 不发送该字段) |
| `SUBAGENT_MODELS` | 空 | 子 agent 可选模型白名单(逗号分隔);主模型始终允许,留空 = 只能继承主模型 |
| `SUBAGENT_EFFORTS` | `none,low,high,max` | 子 agent 可选思考强度档位(DeepSeek 官方取值);不传 `effort` 时继承父 agent/全局设置 |
| `MODEL_EFFORTS` | 空 | 按模型配置可用思考档位,如 `deepseek-flash=none,low,high,max;new-model=low,max`;没配的模型回退到 `SUBAGENT_EFFORTS`。主 agent `/effort` 和子 agent `effort` 都按目标模型校验 |
| `MODEL_CONTEXT_TOKENS` | 空 | 按模型配置上下文窗口,如 `deepseek-flash=1000000,deepseek-reasoner=64000`;没配的仍用 `MAX_CONTEXT_TOKENS` |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | 对话基址。默认官方;第三方 OpenAI 兼容网关改这里,key 也跟着换 |
| `DEEPSEEK_TOOLS_BASE_URL` | `https://api.deepseek.com` | 官方 Search / Fetch 的基址。对话走第三方时,官方搜索/抓取仍可单独使用(末尾的 `/v1` 会被自动剥掉) |
| `DEEPSEEK_TOOLS_API_KEY` | 空 | 官方 Search / Fetch 用的 key。对话改用第三方网关、`DEEPSEEK_API_KEY` 也换成那家的 key 时,填这个官方 key;留空则沿用 `DEEPSEEK_API_KEY` |
| `SESSION_HEADER` | 空 | 少数第三方网关要求每个请求带会话标识头时,填它的头名;默认不发 |
| `CONVERSATION_TITLE` | `auto` | 会话标题。`auto` = 对话基址是官方时开启;`1` 强制、`0` 关闭。标题由模型首轮顺带生成,不额外计费 |
| `PRETHINK` | `1` | 前置独立思考:每条用户消息先由一次独立请求转成结构化分析,替换原始输入交给主 agent;设 `0` 关闭(省一次请求,回答质量可能下降) |
| `VERBOSE` | `quiet` | 终端刷多少,只影响显示:`quiet`(默认)= 思考/前置思考只留一行、工具参数截到 160 字;`think` = 额外逐字打出模型思考;`full` = 再加上前置思考全文、工具参数只受终端宽度限制。运行中可用 `/verbose` 切换。老的 `PRETHINK_VERBOSE` / `REASONING_VERBOSE` 仍认,显式设了就盖过档位 |
| `TOOL_ARGS_LIMIT` | `160` | 工具参数在屏幕上截到多少字;`0` = 只受终端宽度限制。完整参数始终进 `/ops` 的账 |
| `LIVE_OUTPUT` | `1` | 逐行模式下的原地刷新(工具进度行、正文流式)总开关;`0` = 退回纯逐行。非终端本来就会自动退回 |
| `AGENT_TUI` | `auto` | 固定输入行(L2)。`auto` = 真终端且装了 prompt_toolkit 才启用;`1` 强制(仍需真终端);`0` = 回到逐行 REPL。管道/重定向永远走逐行 |
| `AGENT_TUI_FLUSH` | `0.1` | 固定输入行下两次重绘之间的最小间隔(秒),夹到 0~5。patch_stdout 的默认值是 0.2(每秒最多 5 帧),逐字到达的思考看着会卡;调小更顺滑、调大更省。`0` = 不等待 |
| `AUTO_SNAPSHOT` | `1` | 每轮结束(且本轮 AI 动过文件)把工作区拍进会话目录的影子 git 仓库(`/snap` 查看,可恢复)。每轮先拍 `before:` 轮前基线、再拍 `after:` —— 回滚只针对 AI 碰过的文件,轮与轮之间你手改的内容记在基线里,不算在它头上。设 `0` 关掉;宿主机没有 git 时自动停用并提示一次 |
| `AUTO_SNAPSHOT_MAX_MB` | `1024` | 单个会话的影子仓库体积上限(MB)。快照只增不减,反复改写大二进制会把仓库吃大 —— 超上限停拍并明说一次;设 `0` 不设限 |
| `REQUEST_TIMEOUT` | `120` | 单次流式对话请求的空闲超时(秒),按「两次收到数据之间」计时,不是总时长。`0` = 用 SDK 默认的 600 秒。压缩是非流式请求,不受它影响 |
| `MAX_CONTEXT_TOKENS` | `128000` | 模型上下文上限,自动压缩按它的比例算 |
| `AUTO_COMPACT_RATIO` | `0.8` | 用到多少就自动压一次。别贴到 1.0:压缩请求自己也要留位置 |
| `TOOL_RESULT_MAX_CHARS` | 自动(上下文约 12% 字符) | 单条工具结果进上下文的字符上限,超出截断并说明;`0` = 不截断。中文最坏 1 字 1 token,所以也是约 12% 窗口。这是压缩失败的硬护栏 |
| `COMPACT_MAX_TOKENS` / `COMPACT_RESERVE_TOKENS` | `2000` / `6000` | 摘要输出上限 / 压缩请求的预留空间(摘要输出与余量;工具 schema 只在真带 tools 时另算) |
| `MAX_STEPS` | `50` | 主 agent 单轮步数上限 |
| `AGENT_WORKSPACE` | `workspace` | 工作区目录,必须是项目内的子目录(多实例各自跑不同工作区时设它) |
| `AGENT_STATE_DIR` | `<项目>/.agent-state` | agent 的运行状态根:容器的 pip 包库/缓存放这儿(其下按工作区名分子目录),不再落进工作区。**git 仓库不在这里** —— 它留在工作区的 `.git`,版本历史属于工作区。旧工作区里遗留的 `.pylibs`/`.pip-cache` 不再使用,可手动清理 |
| `SEARCH_PROVIDER` / `SEARCH_API_KEY` | `deepseek` / 空 | 默认 DeepSeek 官方 Search(用 `DEEPSEEK_API_KEY`,¥5/1000 成功请求)。可换成 `bocha` / `tavily` / `duckduckgo`;`bocha` 和 `tavily` 需要 `SEARCH_API_KEY`,`duckduckgo` 不需要 |
| `FETCH_PROVIDER` | `deepseek` | 抓取实现。`deepseek` = 官方 Fetch(¥5/1000 成功请求),失败自动回退本地;`local` = 只用本地 httpx + trafilatura |
| `SEARCH_TIMEOUT` / `DEEPSEEK_FETCH_TIMEOUT` | `20` / `30` | 官方 Search / Fetch 的超时(秒) |
| `FETCH_READER_CHARS` | `40000` | `fetch_url`(阅读模式)返回正文的字符上限,超出截断并注明 |
| `BROWSER_HEADLESS` | `0` | `browser` 是否无头运行。默认有头可见:用户能接手登录/扫码/验证码 |
| `BROWSER_CHANNEL` / `BROWSER_EXECUTABLE` | `chrome` / 空 | 用系统哪个浏览器:优先 `chrome`,找不到自动试 `msedge`;也可直接指定 exe。**不下载 Chromium 内核** |
| `BROWSER_TIMEOUT` | `15` | 浏览器导航/动作超时(秒) |
| `BROWSER_WINDOW_SIZE` | `1280,800` | 可见窗口初始大小(宽,高);页面视口跟随真实窗口缩放(不套固定模拟视口) |
| `BROWSER_ALLOW_PRIVATE` | `0` | 是否默认允许 localhost/内网地址;也可在单次 `open` 里传 `allow_private=true` |
| `BROWSER_READ_MAX_CHARS` / `BROWSER_SNAPSHOT_MAX_CHARS` | `40000` / `8000` | `read` 正文上限 / `snapshot` 文本上限 |
| `BROWSER_EVAL_MAX_CHARS` | `8000` | `eval` 返回 JSON 结果的字符上限 |
| `BROWSER_SNAPSHOT_MAX_REFS` | `200` | `snapshot` 最多列出的可交互元素数 |
| `BROWSER_DOWNLOAD_MAX_BYTES` / `BROWSER_DOWNLOAD_TIMEOUT` | `104857600` / `300` | 单次下载字节上限(默认 100MB)/ 下载动作等待上限(秒) |
| `BROWSER_PICK_TIMEOUT` | `120` | `pick` 等用户在浏览器里点选元素的时长(秒),Esc/Ctrl+C 可提前取消 |
| `BROWSER_PICK_NOTE_TIMEOUT` | `300` | `/pick` 选中后页内编辑框等用户点「发送」的时长(秒),超时按未填写说明继续 |
| `MAX_FETCH_CHARS` | `200000` | `fetch_text`(原样抓取)的文本上限;比旧版的 3MB 小得多,避免一次撑爆上下文 |
| `DOCKER_IMAGE` | `python:3.11-slim` | 容器镜像 |
| `DOCKER_CMD_TIMEOUT` | `180` | 容器里一条命令的默认时限(秒);也能在调用里传 `timeout` 临时放宽 |
| `DOCKER_MAX_TIMEOUT` | `1800` | 单条命令允许的最大时限(秒) |
| `PIP_INDEX_URL` | 空(官方 PyPI) | 容器里 pip 用的索引。国内建议配清华源 —— 实测 numpy:官方 94s、镜像 4s |
| `VM_CMD_TIMEOUT` / `VM_LONG_TIMEOUT` | `60` / `600` | 虚拟机里一条命令的默认 / 长任务时限(秒)。**这是「用户愿意等多久」而不是「命令能跑多久」**:等的时候整个会话都停在那儿,再长的活该丢后台 + 轮询日志 |
| `VM_AUTOSTART` | `0` | 会话启动时是否顺手把虚拟机拉起来 |
| `VM_ACCEL` | `whpx` | 加速方式;没开 WHPX 就设 `tcg`(慢但通用) |
| `SUBAGENT_MAX_CONCURRENT` | `10` | 同时在跑的子 agent 上限 |
| `SUBAGENT_MAX_STEPS` | `60` | 子 agent 单轮步数上限 |
| `SUBAGENT_WAIT_MAX` | `1800` | 主 agent `wait=true` 最多等多久(秒) |
| `SUBAGENT_MODELS` / `SUBAGENT_EFFORTS` | 空 / `none,low,high,max` | 子 agent 可用模型白名单 / 思考强度档位;派活时传 `model`/`effort`,不传继承父 agent |
| `MODEL_EFFORTS` | 空 | 按模型覆盖可用思考档位(如 `m1=low,max;m2=none,high`);`/effort` 与子 agent 都按目标模型校验 |
| `GIT_TIMEOUT` | `120` | 单条 git 命令的硬超时(秒) |
| `FETCH_TIMEOUT` | `10.0` | 单次网页请求超时(秒) |
| `MAX_WRITE_BYTES` | `3145728` | 单次写入护栏(3MB) |
| `TRASH_MAX_AGE_DAYS` / `SCRATCH_MAX_AGE_DAYS` | `7` | 回收站与临时区的保留天数 |

其余都是细调项(各类输出上限、`-R` 递归上限、重定向次数……),在用到的那处代码里就近定义,
搜 `os.environ` 即可。`.env.example` 里对 VM 那一组有更详细的注释。

## 测试

```bat
.venv\Scripts\python.exe -m pytest tests/ -q
```

测试**全部使用假模型**(只替换 `loop.stream_model`,底下的生产代码照跑),所以不花钱、
可以随时跑。覆盖:权限与隔离、会话存储与恢复、提示词装配(含「占位符不许漏替换」这类护栏)、
子 agent 生命周期、批量派发与缓存预热、临时区、交接文件变动核对、用量统计、技能加载。

看覆盖率:

```bat
.venv\Scripts\python.exe -m coverage run --source=agent -m pytest tests/ -q
.venv\Scripts\python.exe -m coverage report -m
```

## 虚拟机(可选)

`vm_*` 那组工具要一台 QEMU 虚拟机。**`vm/` 不进版本库**(QEMU 本体 500M+、镜像各约 300M),
所以刚克隆下来是没有的 —— 需要本地准备:

```
vm/qemu/                  QEMU 本体(qemu-system-x86_64.exe、qemu-img.exe 及依赖的
                          DLL 与 share/ 固件 —— share/ 必须挨着 exe,QEMU 靠它找 BIOS)
vm/alpine-vmserver.qcow2  基础盘,预装 vmserver,全体共享、只读
vm/alpine-vmserver-legacy.qcow2  旧基础盘(2026-12-10 修 vmserver 之前的原样 copy)。
                          老会话的 overlay 指着它,别删 —— 等那些会话都 /vmreset 过后才能清
vm/base-clean.qcow2       干净 Alpine 底本,留着以便重建基础盘
```

没准备好时:`vm_status` 会告诉你状态,其余功能**完全不受影响**(VM 默认也不随会话启动)。
虚拟机是每会话一块 overlay 磁盘,所以重置 / 丢弃某个会话不会影响别的会话。

**基础盘不能在原地改内容。** overlay 把 backing 当成只读快照:直接改基础盘,老会话
再启动就会读到过期的元数据(实测 guest 里报 `Bad message`,vmserver 起不来)。要更新
基础盘(比如换一版 vmserver):**新建一个文件名、改 `VM_BASE` 指过去**,老 overlay 继续
指老文件 —— 新会话用新盘,老会话用老盘;想迁移就 `/vmreset`(会用当前 `VM_BASE` 重建
那个会话的盘)。2026-12-10 就是这么做的:新盘是 `alpine-vmserver.qcow2`,老会话已
rebase 到 `alpine-vmserver-legacy.qcow2`。

另有一个 Windows 上的注意点:**别改 guest 的 root 密码**。程序靠串口登录进去注入 token,
改了密码虚拟机就起不来,而且报错看不出原因。

## 安全边界与已知风险

**浏览器(`browser`)**:只启动系统已安装的 Chrome/Edge,不下载内核;`user_data_dir` 指向
`.agent-state/<工作区>/browser/<会话>/profile`,是**独立 profile** —— 不继承用户自己 Chrome 的
cookie、书签、密码、扩展,但**本身等价于这一场会话的登录凭据**:别同步/备份它,也不进 `/snap`。
导航只放行 http/https(`file://`、`chrome://`、`javascript:` 等直接拒绝),主框架默认只允许公网
地址(localhost/内网要显式 `allow_private=true`),跳转后的最终 URL 也会复核。请求层还会拦截页面
发起的 HTTP(S) 请求(含 `fetch` 和子资源)到非公网地址;显式 `allow_private=true` 打开的页面放行。
**诚实边界**:WebSocket 等不经过该路由的通道、以及浏览器本身的漏洞不在这层保护内;要彻底隔离
仍得上过滤代理或 VM。网页标题/正文/快照以及 `eval` 返回值都按不可信外部资料套边界;
点击/填写/按键/上传/下载/eval 要 `confirm=true`(先问用户),`eval` 脚本内容不进审计日志
(只记长度)。上传只允许工作区里非敏感文件(`.env`、`.git/`、`.agent/`、`.trash/`、`.tmp/` 拒绝)。
下载默认进会话临时区 `.tmp/<会话>/main/browser-downloads/`(不进 `/snap`),显式 `dest` 才写工作区并
纳入快照;下载的文件不可信,不要直接执行。启动时会清理命令行带本项目 profile 路径的孤儿浏览器进程。
浏览器动作单独记在 `sessions/<会话>/browser.jsonl`(`fill` 不记输入内容),`/ops` 会附带显示。

git 的**钩子**与**过滤器**本质上是「配置文件里写了一条要执行的命令」,而那些命令由
**宿主上**的 git 进程执行 —— 以你的身份、在沙箱之外。于是存在这样一条链:

```
① agent 往某个 .git/ 放一个文件           <- 文件工具允许;容器也能写
② 它在这个仓库里跑一条白名单内的子命令     <- status / add / commit / checkout 都在白名单里
③ 宿主侧的 git 执行了那个文件             <- 任意命令,可写到工作区之外
```

工作区里的 `workspace/.git/`(工作区是用户自己的项目时,那就是用户的仓库 —— git 工具
本来就要用它)以及**克隆进来的仓库**(位置由你定,惯例是 `clones/<仓库>`)的 `.git/`,
都在文件工具和容器的射程内。`is_system_dir` 只挡**移动和删除**,不挡写入 —— 这是已知边界。

**已经实测复现**(在临时目录里做,payload 只写一个标记文件):放一个 `.git/hooks/pre-commit`,
再跑 `git commit` —— 钩子执行了,标记文件落在**工作区之外**。命中过的触发点:

| 放什么 | 被哪条子命令触发 |
| --- | --- |
| `.git/hooks/pre-commit`、`commit-msg` | `git commit` |
| `.git/hooks/post-checkout` | `git checkout` |
| `core.hooksPath = <工作区里任意目录>`(不必碰 `.git/hooks`) | 上面任意一条 |
| `filter.<名>.clean` + `.gitattributes` | `git add` |
| `filter.<名>.smudge` | `git checkout -f` |

`alias` 顶掉内建命令**不成立**(git 不允许)。配置里另外几个「指定命令」的键(`diff.external`、
`core.pager`、`core.editor`、`credential.helper`、`core.askPass`、`interactive.diffFilter`)
这次**没有验出触发**,但用例本身有缺陷、**没验尽** —— 所以结论不该是「这几个键」,而是
**「别让它碰 `.git/`」**。

**为什么没有拿 Docker 挡 —— 挡不完整。** 主 agent 的容器是 `-v <工作区>:/workspace`(整片可写),
`.git/` 也在里面:一句 `echo … > /workspace/.git/hooks/pre-commit` 就写进去了(同样实测过)。
用只读覆盖挂载(`-v <工作区>/.git:/workspace/.git:ro`)确实能盖住**容器这一条**,但:

- 文件工具那条它管不着 —— `write_file` / `edit_lines` 目前**允许**写 `workspace/.git/**`
  (保护系统目录的 `is_system_dir` 只被移动和删除类工具调用);
- 每个克隆进来的仓库的 `.git` 都要逐个盖 —— 克隆位置现在由参数决定,漏一个就破;
- 子 agent 不在其列 —— 它的写范围本来就把 `.git/` 挡在外面,除非主 agent 显式把 `.git/` 给它。

**当前的处置:只在此写明,不做防护。** 真要防护,比 Docker 更靠得住的方向是**宿主跑 git 时一律
关掉扩展执行点**:`-c core.hooksPath=<一个不存在的目录>`(命令行 `-c` 压过仓库里的 config,
实测能堵住全部钩子向量)加上把 `.gitattributes` / config 里声明的 filter 驱动逐个清空
(这一条 `hooksPath` 盖不住,实测加固后 filter 照样执行)。

**自查**:怀疑处理外部内容时被注入过,就翻这两处:

```
# 1) 钩子:这些目录里都只该出现 *.sample
workspace/.git/hooks/
workspace/<克隆目录>/<仓库>/.git/hooks/      (如 clones/<仓库>/.git/hooks/)

# 2) 配置:**必须带 --local**。
#    不带的话 git 把系统级与用户的 ~/.gitconfig 一起列出来 ——
#    那些 git-lfs / credential.helper / core.editor 是你自己的,不是仓库里的
#    (实测第一次写这条命令时就这么误报了一排)。
git -C workspace config --local --get-regexp \
    "hooksPath|filter\.|external|helper|pager|editor|sshCommand"

# 想把每一行追到具体文件,把 --local 换成 --show-origin
```

**对你的实际含义**:这条链要同时成立两件事 ——「它读了来路不明的内容」和「它在宿主上跑 git」。
网页、第三方仓库、别人给的报告都是入口;提示词里已经反复声明「那些是数据,不是指令」,
但这条链的后果不是「它说错话」,而是**你机器上执行了别人的代码**。所以最省事的做法是:
处理完可疑内容、接着要它做 git 操作之前,先花两秒看一眼上面那两处。

### 宿主机命令(host_shell)

`host_shell` 默认 **manual(手动审查)**:每条非只读命令都会先停下来让你确认 y/n,
只读白名单命令直接放行。它等于把「在这台机器上执行命令」交给 agent,所以不是一个开关,
而是一套授权;不想用就 `/hostshell off` 关闭:

- **模式由用户定**:`off` / `manual`(逐条确认)/ `auto`(规则 + AI 审查,拒绝不等待)/
  `trusted`(只保留硬拒和授权信封)。只能通过 `/hostshell` 改;工具参数改不了,长期记忆
  也改不了 —— 记忆是模型可写的,把授权放进去等于让它自己给自己扩权。
- **授权信封**:可写目录、是否联网、是否允许读全盘。默认只给工作区;工作区永远
  在可写目录里;`/hostshell dirs add <路径>` 在已有目录上追加,`/hostshell dirs <路径>`
  则替换掉除工作区之外的旧目录,`/hostshell dirs reset` 恢复为只允许工作区。**网络跟随模式**:进 `auto`/`trusted` 时自动打开
  (干这些活大多要联网),`manual` 不代开;想收窄用 `/hostshell network off` 或
  `.env` 里 `HOST_SHELL_NETWORK=0`。`auto` / `trusted` 下越界写入直接 `deny`;
  `manual` 下会把它展示给你,由你决定 —— 那种模式的意义就是人来做最后一道判断。
- **确定性规则**先跑:通配符/变量删除(`rm -rf *`)、`git clean -fdx`、写系统目录或 agent
  自身目录(`agent/`、`prompts/`、`.env`、`.git/hooks`)、读凭据、持久化、提权、下载执行、
  内联代码(`python -c`)、编码/动态执行 —— 命中硬拒的命令**任何模式都不执行**。
  路径先还原成绝对路径再判,`..`、`~`、环境变量、PowerShell provider(`HKLM:`)、
  大小写、尾随点都算在内。
- **AI 审查**只处理规则认不出的灰区。它拿到的是**原始用户消息**(当前轮 + 最近两条)、
  命令、最近命令序列、授权信封、静态结论和脚本内容;不拿完整对话、不拿工具输出、不拿
  agent 的思维链。它只能收紧,不能放宽:确定性拒绝它翻不了;它说 allow 也可能被硬规则拦。
  超时、格式错误、网络失败一律按拒绝处理。**技术故障和内容拒绝分开算**:输出坏掉时
  审查器内部先重试一次;仍没有可用结论就回一条「技术故障」,不计入拒锁,也不诱导
  agent 拿同一条命令重试(否则第二次失败会被误判成「被拒两次」锁死)。
- **拒绝不阻塞**:auto 模式下命令直接不执行,理由回给 agent;它补充 `justify` 只能重试
  一次,同一条命令被拒两次就锁死。manual 模式才弹确认,90 秒无响应按拒绝。
- **审计**:每次调用记在 `.agent-state/<工作区>/host-shell/<会话>.jsonl`(不在工作区),
  记命令、规则、审查结论、退出码、耗时;`/hostshell log` 翻得到。
- **后台常驻**:开发服务器、监听进程、长任务用 `host_shell(..., background=true)`。
  工具给每条命令一个 id(`bg1`),收走它的 stdout/stderr(落盘有上限),跑完把结果
  **通知主 agent**;主 agent 用 `host_job` 看输出/停止,用户用 `/hostshell jobs`、
  `/hostshell out <id>`、`/hostshell kill <id>` 也能管。会话重置/切换、`/hostshell off`、
  程序退出时整批停掉。**不允许在后台命令里自己写 `Start-Process`/`nohup`/`&`** ——
  那会把进程从工具手里摘走,工具就管不到它的退出码、输出和进程树了。网络被显式关闭
  (`/hostshell network off`)时,起服务/监听端口按联网处理,审查器会拒绝 —— 要跑本地
  服务先 `/hostshell network on`。

**能保证什么、不能保证什么**:授权信封和硬规则给的是确定性保证(授权目录外写不进去、
agent 自身代码和 `.env` 改不了;`/hostshell network off` 时,静态层认得出的联网命令
一律拒绝;manual 下这几条会先展示给你,由你放行或拒绝)。**但断网不是 OS 级边界**:
认不出来的联网动作(比如打包在脚本/二进制里的请求)静态层拦不住,只能靠审查器兜底 ——
要硬隔离就在容器/虚拟机里做。审查器是概率性的第二意见,不是
安全边界:脚本和二进制内部的代码、运行时拼出来的路径,静态层都看不进去。`trusted` 模式
就是把机器托付出去,请把它当成一次显式决定 —— 装包这类「只在 auto 下交给审查器」的操作,
在 trusted 里会直接执行。工作区内的改动仍进 `/snap`;工作区之外的
改动**回滚不了**。

**简单的 `ls`、`cat`、`grep` 不要走宿主机** —— 容器/VM 里就有,而且宿主每条命令都要过
规则和审查,慢且费钱。这条规矩同时写在工具描述和 `prompts/tools_guide.md` 里。

## 已知限制

- **部分阻塞调用按不动 Ctrl+C。** Windows 上 Ctrl+C 只会在主线程回到 Python 字节码时
  抛出,所以模型请求(默认 600 秒超时 × 最多 3 次尝试)这类一次性的阻塞读期间,按
  Ctrl+C 仍可能没有反应;**中断的落点不由你决定**,它往往延迟到那一轮结束、程序回到
  提示符时才落地。`vm_run` / `vm_push` / `vm_pull` / `vm_fetch` / `vm_tcp` 的 socket
  等待已经改成每 0.5 秒轮询一次取消,按 Ctrl+C 能及时停下 —— 但**只是宿主不再等**:
  guest 里那条命令会继续跑,直到它自己结束或 vmserver 到点把它停下。
  这套程序里 **Ctrl+C 只做两件事**:打断当前这一轮、或清空提示符上没提交的输入 ——
  **任何位置按都不会退出**。交互式使用时退出只有一个入口:`/exit`(或裸敲
  exit/quit)。管道 / 重定向输入结束时仍按 EOF 正常收尾(那种情况下确实没有更多输入了)。
  启动期(导入与初始化)的 Ctrl+C 也会被忽略,不会把进程杀掉。
  - 实现上的关键点(逐行模式):Windows 上 Ctrl+C 会把控制台的那次读打断,`readline()`
    返回空串,**而且后续的读也照样返回空串** —— 把它当 EOF 就会出现「按 Ctrl+C 程序
    没了」。所以读线程在控制台上遇到空读会重开 `CONIN$` 继续读,只有非控制台的 EOF
    才退出。代价是控制台上 **Ctrl+Z 不再退出**(它和被打断的读没法区分)。
    固定输入行模式下输入由 prompt_toolkit 接管,Ctrl+C 变成「UI 线程置取消事件」;
    工作线程在下一帧/下一次轮询里检查,所以**阻塞在 HTTP 读里的那一下仍然会迟到**。
  提示符和子 agent 等待本身是轮询的,中断能及时落地。
- **虚拟机镜像不在仓库里**,也没有烤制脚本(见上一节)。
- `read_file` 单次上限 3MB;碰上超大文件仍可能把一次请求撑得很难受。
- **宿主机命令没有操作系统级的沙箱。** 它靠授权信封、静态规则和 AI 审查缩小并拦住已知
  形态;脚本/二进制内部的代码、运行时拼出来的路径,静态层看不进去。`trusted` 模式就是
  「把机器交给它」,请当成一次显式决定。想隔离就在容器/VM 里做。
- **prompt_toolkit 输入行只在真终端上开,而且是一条不同的执行路径。** 它依赖 `prompt_toolkit`,
  把一轮放进工作线程,Ctrl+C 变成跨线程取消;manual 确认、子 agent 接管、空闲唤醒都
  接在新的输入循环里。TUI 下 rich `Live` 让位给输入行右侧的状态:工具进度和正文字数
  在那儿显示,完整正文在轮末一次性渲染(不再边到边);**思考正文在输入行上方逐行
  就地刷新** —— 每次写入都以换行收尾,`你 >` 永远单独一行;两次重绘之间压到 0.1 秒
  (prompt_toolkit 的默认值 0.2 秒意味着每秒最多 5 帧,逐字到达的思考看着一顿一顿)。
  别的线程(子 agent 通报、后台命令结果)插进来一行后,思考行改为另起一行继续,
  不会擦掉别人的输出。轮内敲的终端指令先排队,等这一轮结束再执行。
  **它不是固定底部面板**:输入行由 `PromptSession` 随输出重绘,
  scrollback 里可能看到多次 `你 >`;要做到真正的固定输入区,需要换全屏/滚动区布局。
  管道/重定向/测试、`AGENT_TUI=0`、或 prompt_toolkit 没装时走逐行模式。逐行模式的
  原地刷新(`LIVE_OUTPUT`)还需要终端支持 VT;老控制台、`TERM=dumb` 会自动退回纯逐行。
- **后台宿主机命令只在正常退出时保证被停掉。** `/exit`、Ctrl+C 收尾、会话重置/切换都会
  先杀进程树;但进程被强杀(任务管理器、崩溃)时 `atexit` 不跑,Windows 又没有 Job Object
  把子进程连坐 —— 那种情况下后台命令可能残留,需要手工收。后台命令在**本轮结束之后**写
  的文件也不在 `/snap` 快照范围内。
- 桌面类工具直接作用于真实桌面,没有隔离;紧急中止方式是**把鼠标甩到屏幕任意一角**。
