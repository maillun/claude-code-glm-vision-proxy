# Claude Code 图片预处理代理

本地 C 车道小工具。功能边界：为指定文本主模型处理 Anthropic 图片块；其他模型透传。规模：单机 Claude Code，单请求上限 64 MiB，视觉结果内存缓存最多 128 条 / 8 MiB。验收：纯文本透传、图片先识别后交主模型、SSE / 工具消息结构保持、失败明确报错、配置可回滚。

```text
Claude Code → 127.0.0.1:15722 → CC Switch 127.0.0.1:15721 → 文本主模型（默认 GLM-5.3）
                   └─ 图片 → 智谱视觉模型（默认 GLM-5.3-Flash）→ 图片解析文字
```

只用 Python 3.10+ 标准库，不安装依赖。CC Switch 必须保持运行；它继续处理主模型请求的凭据、模型别名和供应商路由。默认匹配裸 `glm-5.3` 或 `ccs-claude-zhipu--glm-5.3`（可带 `[1M]`），由配置文件决定，可换成任意 `ccs-claude-<别名>--` 前缀的模型。不会强制转换未配置的供应商、不会剥掉 CC Switch 路由前缀。

## 模型选择面板

```bash
python3 manage.py ui
```

在 `http://127.0.0.1:15723` 打开本地面板（前台运行，Ctrl-C 停止；也可 `python3 panel.py --no-browser` 不自动开浏览器）。面板从 CC Switch 数据库只读列出 claude 端全部供应商和模型（含 `ANTHROPIC_DEFAULT_OPUS/SONNET/HAIKU/FABLE_MODEL` 槽位），可视化选择：

- **文本主模型**：接收图片转写文字后继续推理的模型，任意供应商均可；
- **视觉模型**：解析图片的模型，凭据限 baseUrl 为 `open.bigmodel.cn` 的官方智谱供应商，可手输列表外模型名（如 glm-4.6v）；
- **开关**：是否同步把所选文本模型设为 Claude Code 默认模型（写入 `settings.json` 的 `model`，勾选时走 `enable` 同一套备份/回滚机制）；默认模型是否带 `[1M]` 后缀（非 glm 系模型选时会自动取消勾选，可手动改）。页面实时预览最终写入的 model 字符串。

点「应用并重启代理」后：配置原子写入 `~/.claude-vision-proxy/config.json`（0600）→ 代理重启生效（在途请求会瞬断）→ 按开关执行 enable。面板只监听环回、拒绝异源 Origin 与非环回 Host（防 DNS rebinding 读状态）、响应不含任何凭据。

注意事项：CC Switch 里供应商别名只允许小写字母数字与连字符；别名不合规则时默认模型回退写裸模型名（代理仍能匹配转换）。面板按钮请求期间防抖，且代理启停在进程内互斥；但 CLI 与面板是两个进程，请不要在面板「应用中」时同时跑 `manage.py start/stop/restart`。

「退出」按钮只退出图片解析能力，是「应用」的逆操作，点击后需二次确认：Claude Code 指向代理时先回滚（只恢复仍等于代理所设值的字段，保留之后的其他修改），再停止代理。面板保持打开并刷新状态，点「应用并重启代理」即可重新启用。停止前沿用命令行的守卫——Claude Code 仍指向代理（例如没有回滚记录）时不停止，返回明确错误，便于查看原因后重试。退出后已打开的 Claude Code 会话仍指向 15722，需重新打开。

## 配置文件

`~/.claude-vision-proxy/config.json` 是模型选择的唯一持久来源（面板即它的可视化编辑器）：`text_models`（基础模型名列表）、`text_provider_id`、`vision_model`、`provider_id`（视觉凭据供应商）、`suffix_1m`、`port`、`main_upstream`、`db`。文件缺失或损坏时逐字段回退内置默认，代理照常启动。命令行显式参数优先于配置文件，配置文件优先于内置默认。代理重启（`manage.py restart`）后配置生效；`/healthz` 返回实际生效的模型清单。

## 桌面启动器

`VisionProxy Launcher.app`（本目录内，桌面有别名）：双击即完成「启动代理（幂等）→ 后台拉起面板 → 打开面板页面」。Finder/Dock 启动的进程只有系统最小 PATH，启动器内部按绝对路径探测 Homebrew Python ≥3.10；若 Claude Code 当前未指向代理，仅弹通知提醒在面板中「应用并重启代理」，不代改配置。启动器日志在 `~/.claude-vision-proxy/launcher.log`，面板日志在 `panel.log`。重建（改图标/脚本后）：`python3 build_launcher.py`，会重新生成 app 并保留桌面别名。

## 操作

在此工具目录执行：

```bash
python3 -m unittest -v
python3 manage.py start
python3 manage.py status
python3 manage.py enable
```

`start` 仅启动后台进程；`enable` 才更改用户的 Claude Code `settings.json`：只改 `env.ANTHROPIC_BASE_URL` 和顶层 `model`，将默认模型设为 `ccs-claude-zhipu--glm-5.3[1M]`。其余字段保留。随后重新打开 Claude Code；已有会话显式 `/model` 覆盖、shell 环境变量等仍可能覆盖默认值，运行时应检查 `/model`。

状态 / PID / 私有日志 / 完整配置备份位于用户目录 `.claude-vision-proxy/`，目录权限 700、备份权限 600。日志不输出请求、图片或密钥。运行时从 CC Switch SQLite 只读获取指定官方智谱供应商凭据，不额外复制凭据配置。备份本身包含原有设置，因此也应保持私有。

CC Switch 切换配置时可能把 Claude Code 地址或默认模型覆盖。`status` 同时检查进程、地址、模型；若被覆盖且仍指向 CC Switch 15721，可再次 `enable` 应用，并重新打开 Claude Code。新一次覆盖前状态会另行备份，旧备份保留。不自动修改 CC Switch 数据库，不写它的供应商设置。

回滚：

```bash
python3 manage.py rollback
python3 manage.py stop
```

回滚逐字段比较：仅恢复仍等于代理所设值的字段（model 与启用时实际写入的值比较，记录在 `active.json` 的 `model_set`；旧版记录回退到 `ccs-claude-zhipu--glm-5.3[1M]`），保留用户随后做的其他修改；冲突时保留回滚记录并提示字段名。回滚后重新打开 Claude Code。`stop` 拒绝停止仍被当前 Claude 配置引用的代理；`restart` 无此守卫（面板应用配置需要），设置仍指向代理时会提示在途请求瞬断。

后台进程不随系统重启自动启动。重启电脑后，打开 Claude Code 前执行 `start`；或者先回滚，恢复原来的 CC Switch 直连。

## 行为及限制

- 用户图片及工具结果中的嵌套图片，结合它所在消息的文本交给 Flash；以图片内容和同一消息的问题缓存结果，历史图片不会因新一轮问题而重新收费。同一图以新问题再次提交会重新解析。缓存只在内存中，重启后清空；同时发来的相同图片可能重复调用一次。
- 图片解析文字明确标记为参考资料。图片信息经文字转述存在细节损失；Flash 标注不确定内容，空输出、截断、HTTP 错误一律返回明确 502，不静默丢图、不把原图传入纯文本模型。
- Flash 使用智谱官方 Anthropic 入口和指定凭据，关闭 thinking，仅生成图片解析；主模型的 thinking / tools / system 等保持原请求。
- 视觉调用属于真实 API 请求，会消耗对应账户额度；接口实测成功不代表已经核实套餐计费。套餐额度归属仍以智谱账户说明为准。
- 支持 Anthropic `/v1/messages` 与 `/v1/messages/count_tokens` 的图片转换；计数请求遇到图片也会调用视觉解析。其他路径透传。
- SSE 流式转发保留事件内容，去除上游分块传输标头后直接流出；不缓冲整个回答。上游已开始响应后断开时，只关闭连接，不向 SSE 追加 JSON。
- 只监听 IPv4 loopback，拒绝浏览器 Origin、压缩请求体和 chunked 请求体。Claude Code 常规 Content-Length JSON 请求适用；响应压缩保持原样。
- 不作为公网服务或多用户服务使用；没有自动启动、自动重试、持久化视觉缓存、对 PDF 的额外解析。

前台自定义运行（管理脚本只管理默认端口）：

```bash
python3 proxy.py --port 15722 --main-upstream http://127.0.0.1:15721 --vision-model glm-5.3-flash
```

`--text-model` 可重复传入覆盖文本模型匹配列表（优先于 config.json）。`--provider-id` 可指定 CC Switch 中另一个官方智谱供应商；视觉目标限制为 HTTPS `open.bigmodel.cn`。`--db` 可指定 SQLite 路径。主上游限制为本机 HTTP 地址，拒绝转发到自己。

验证记录只代表本机工具验证，不涉及 DMP 测试环境或业务部署。
