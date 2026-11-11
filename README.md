# Claude Code GLM Vision Proxy

一个探索性本地工具：让 **GLM-5.3 继续作为 Claude Code 主模型**，遇到图片时先调用 **GLM-5.3-Flash** 转成文字，再通过 CC Switch 交给主模型处理。

适合想直接粘贴截图，同时继续使用纯文本主模型进行分析、改代码和工具调度的场景。实现使用 Python 3.10+ 标准库，无第三方依赖。

```text
Claude Code → 图片代理 15722 → CC Switch 15721 → GLM-5.3
                    └─ 图片 → GLM-5.3-Flash → 解析文字
```

## 探索方法与实现说明

[阅读探索记录与技术方案](docs/EXPLORATION.md)：问题怎么拆解、为什么采用请求预处理、图片如何替换、缓存如何减少重复调用，以及方案的适用边界。

## 前置条件

- 已安装 Python 3.10+、Claude Code 和 CC Switch。
- CC Switch 的本地代理在 `http://127.0.0.1:15721` 运行，已经能够调用 GLM-5.3。
- 智谱供应商配置存在于 `~/.cc-switch/cc-switch.db`，上游是 `https://open.bigmodel.cn/api/anthropic`。
- 该账户能够调用 `glm-5.3-flash` 的图片输入。套餐额度与计费归属需自行确认。

当前内置的主模型别名为 `ccs-claude-zhipu--glm-5.3[1M]`。这是原验证环境的 CC Switch 路由别名，并非所有安装通用；启用前确认你的 CC Switch 能识别它。若别名不同，需要同步调整 `manage.py` 的 `MODEL` 与 `proxy.py` 的 `MAIN_MODEL`，不能只修改其中一个。

## 快速开始

下载本仓库，进入仓库根目录。先运行无需真实凭据的本地测试：

```bash
python3 -m unittest -v
```

查看你的 CC Switch 智谱供应商编号。以下命令只打印供应商 ID 和名称，不读取或展示 API Key：

```bash
python3 - <<'PYCODE'
import sqlite3
from pathlib import Path
path = Path.home() / '.cc-switch/cc-switch.db'
with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as conn:
    for provider_id, name in conn.execute(
        "SELECT id, name FROM providers WHERE app_type = ?", ('claude',)
    ):
        print(provider_id, name)
PYCODE
```

选取使用官方智谱接口的那一项，替换下面的占位值：

```bash
export CLAUDE_VISION_PROVIDER_ID='YOUR_CC_SWITCH_ZHIPU_PROVIDER_ID'
python3 manage.py start
python3 manage.py status
python3 manage.py enable
```

`enable` 会先备份用户的 Claude Code 设置，再调整 `env.ANTHROPIC_BASE_URL` 和顶层 `model`。已有配置的其他字段保留。入口必须原本指向 CC Switch 15721；不要把它直接用于任意上游配置。

重新打开 Claude Code，执行 `/model` 核对主模型，然后发送一张图片。旧会话的模型选择、命令行参数或环境变量可能覆盖默认设置。

## 常用操作

```bash
# 查看进程、入口及默认模型
python3 manage.py status

# CC Switch 重新应用配置后，恢复代理入口
python3 manage.py enable

# 恢复之前的入口和默认模型，然后停止代理
python3 manage.py rollback
python3 manage.py stop
```

状态和私有备份保存在 `~/.claude-vision-proxy/`。备份含原配置，请勿上传。回滚按字段比较，保留用户后续修改；遇到冲突会提示，不强行覆盖。

**没有安装开机自启。** 电脑重启后，需要重新设置供应商 ID 环境变量并执行 `start`。请保留代码所在目录；管理脚本按当前脚本路径启动代理。

前台运行与自定义参数：

```bash
python3 proxy.py --provider-id YOUR_CC_SWITCH_ZHIPU_PROVIDER_ID   --port 15722 --main-upstream http://127.0.0.1:15721   --vision-model glm-5.3-flash
```

管理脚本只管理默认端口。自定义端口需要手动管理 Claude Code 的入口设置。

## 文件结构

```text
proxy.py             请求转换、视觉调用、缓存、HTTP/SSE 转发
manage.py            进程管理、配置备份、启用和回滚
test_proxy.py        本地单元及真实 HTTP 夹具测试
docs/EXPLORATION.md  探索记录、设计逻辑及限制
```

## 费用与边界

- 启动程序不消耗模型 token。纯文本只走主模型；图片额外调用 Flash，转写文字也会计入后续主模型上下文。
- 缓存以图片和同条消息的问题为依据，最多 128 条 / 8 MiB。重启、逐出或首次并发可能导致再次识图，不保证每张图片只调用一次。
- 支持目标模型的 Anthropic 图片块及嵌套工具结果图片；不额外处理 PDF。其他模型原样转发，不会自动得到图片兼容能力。
- 首次识图会延迟主模型开始回答。多图串行处理，文字转述也可能丢失视觉细节。
- 图片消息的 token 计数接口也会触发视觉解析；之后可复用缓存。
- 仅用于可信本机环境，监听 IPv4 loopback，未实现多用户鉴权，不适合公网服务。
- Claude Code 与 CC Switch 的版本、模型别名及智谱接口能力可能变化。现有验证不保证适用于所有安装。

## 验证范围

本地测试覆盖目标模型路由、原始文字请求、嵌套工具结果、缓存、失败保护、SSE 流式、401/429 错误透传、连接失败和配置回滚。

原始本机实验中，真实截图经 Flash 转写后，GLM-5.3 正确回答并保持 SSE。GitHub 仓库版本移除了个人供应商编号，需要按你的配置填写。真实调用会消耗账户额度，不包含在默认测试中。

本项目作为探索方法和原型保存，尚未声明开源许可证。
