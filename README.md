# U校园本地训练助手

Windows + ADB 的本地控制、音频采集和流程执行工具。目标是让已审阅的训练步骤执行得更快，并尽量让手机主屏继续可用。

本项目不直接调用语言模型服务、不提供题库或账号，也不自动发现并提交整周作业。助手或使用者负责读取题目、准备回答和批准路线；程序执行已确定的步骤并核对应用状态。

## 当前能力

| 目标 | 已有实现 | 验证范围 |
|---|---|---|
| 减少模型往返 | 持久连接、状态差异、整阶段计划、常驻转写与题意判断请求 | 整组跟读与完整 10 轮 AI 已通过；常驻 Pre/While 整段仍待验收 |
| 不占手机主屏 | 无线 ADB、scrcpy 副屏、显式显示屏控制 | 同一台 Android 17 / 1440×3200 设备完成无线副屏四项听力及 USB 私有副屏三项口语 |
| 无需外放收音 | 电脑 PCM → U校园录音；只采 U校园 UID 的播放 | 短词、完整 10 轮 AI、85.774 秒口语直送和长听力采音已有验证 |
| 避免误操作 | 页面锚点、过期快照拒绝、选择后回读、未知结果不重试 | 新计划执行器含断线、动画变化、暂停与清理测试 |
| 可量化 | 本地步骤耗时/调用计数、独立 token 元数据审计 | 尚无同条件整周耗时或总 token 降幅结论 |

听力正文可用一条 `review` 命令取回同屏题组和带时间范围的听力依据。换一组题时，同一文件已提取的字幕范围可直接复用；同次采音的转写有缺段时可只补转缺段。周进度可单独读取，断线后可拿断点核对当前页面。已用往期平台记录和本机音频验证。[使用方法](docs/WORKER.md#正文题组与断线核对) · [同样本时间和数据量](docs/BENCHMARKS.md#同一篇换题与部分转写缓存) · [两个压缩包的采用范围](docs/VALIDATION.md#两个压缩包的采用范围)

已测无线同页读取中位数 **2265 → 8.09 ms**，不代表整周快 280 倍。完整状态数据 **33347 → 2895 字节**，也不代表计费 token 减少 91%。[测量口径与限制](docs/BENCHMARKS.md)。

2026-11-11 口语三项均完成，平台显示本周已达标、总计 3 次。最终两个完整 AI 批次各 10 轮，实测 **2 分 10 秒–2 分 31 秒**；早期技能记录为 3 分 18 秒。题目、语音与准备工作不同，这不是同条件 A/B，也不包含前期适配和恢复耗时。[完整验收范围](docs/VALIDATION.md)。

2026-11-16 的运行暴露了新的中断原因：Pre 判断完成后的日志参数冲突，以及口语展开动画中的读屏变化。维护版已修复日志、基础复数到实际词头的匹配，并将动画读屏纳入现有有界只读等待；离线测试覆盖真实日志写入和读屏恢复。[当次耗时记录](docs/BENCHMARKS.md#2026-11-16-首篇听力回归)显示决策交接和准备空档仍占较多时间，修复后的完整 Pre/While 提速尚待真机验收。

## 环境

- Windows、PowerShell 7、Python 3.11+（本地验证使用 3.13）。
- 现有 Android SDK Platform Tools；构建辅助程序需要 JDK 21、Android SDK Platform 36、Build Tools 36.0.0。
- 目标应用包名 `cn.unipus.cloud`。历史实测版本 2.8.8；其他版本先校准页面和音频。
- 副屏与数字音频复用用户自行取得的 **scrcpy 5.0.1** 运行时。其他版本未验证其内部类兼容性。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:UCAMPUS_ADB = '<已有 adb.exe 的完整路径>'
$env:UCAMPUS_SERIAL = '<本次已授权设备序列号或 IP:端口>'
$env:UCAMPUS_WORK = Join-Path $PWD 'work\current'
python -X utf8 skill/scripts/doctor.py
```

请使用已激活的虚拟环境或显式使用 `.venv/Scripts/python.exe`。本地语音转写、视频流解码才需要 `requirements-optional.txt`；不会自动下载模型。默认使用仓库内 `skill/scripts`，也可用 `--skill` 指定现有技能，保留原环境。

英文语音优先使用本机 SAPI；失败时可通过 `UCAMPUS_FFMPEG` 指向已有、含 libflite 的 FFmpeg。生成结果先验证非空 PCM16 再发布，已有输出不覆盖，不能复用失败留下的空 WAV。

## 准备设备

按 [设备与音频设置](docs/SETUP.md) 完成 USB 授权、无线连接、辅助服务和音频路径检查。准备是显式操作；启动 Python 客户端不会安装 APK、启用无障碍、修改音量或创建防火墙规则。

辅助程序源码在 `bridge/`，不含个人签名密钥。构建只生成文件，不安装：

```powershell
pwsh -File bridge/build.ps1 -Jdk '<已有 JDK 目录>'
pwsh -File audio-injection/build.ps1 -Jdk '<已有 JDK 目录>'
```

已安装旧辅助包时，继续使用原签名与合适的版本号；不要用新密钥覆盖或卸载现有服务来绕过签名冲突。`bridge/build.ps1 -KeyStore` 可指向原来的本地测试密钥。

## 一次执行已审阅的阶段

需要连续训练时，优先使用[常驻执行入口](docs/WORKER.md)：先固定本次运行副本，在同一进程内执行 Pre、已审阅计划和转写，只在需要题意判断时返回问题。USB 与无线使用相同音频代码；新增入口及本次兼容修复的验收范围见[验证记录](docs/VALIDATION.md)。

口语按[整组口语入口](docs/SPEAKING.md)执行：完整句子清单与明确断点用于跟读，已审阅回答数组用于 AI 对话；电脑声音按目标 UID 直送，长语音上限显式设置为 1–120 秒。主屏视频自动向副屏投放窗口时，可使用[固定版本的私有副屏补丁](scrcpy-private/README.md)，保留原有遮挡保护。

需要耳机或主屏声音免打扰时，另一路 U校园 UID 输出采音应跨题、跨阶段持续保持，训练结束再释放；输入直送仍按轮释放。维护版可显式采集最长 2 小时，默认仍为 30 秒；旧探针上限为 900 秒，使用长会话前须更新并核对能力握手。仅有 PCM 直送或 `speaker_playback=false` 不代表 AI 播放已隔离，安全停止方式见口语入口。

2026-11-17 续接后，平台已确认本周听力总计 5 次、口语总计 3 次，均已达标；用户确认恢复输出采音后耳机已无课程声。维护版还修复取消错误被清理掩盖、Pre 重复词头与词性标签误判，以及动画读屏中断。该轮包含调试和断线恢复，最新 Pre 修复尚未独立完成整组真机验收，极短视频配音也仍有截掉开头的限制；[实测记录](docs/VALIDATION.md)和[完整耗时口径](docs/BENCHMARKS.md)不将平台达标等同于整周提速或音频内容完整。

先读一次实时控件，准备带页面/题目锚点及后置条件的 JSON 计划，再执行整个阶段。

```powershell
python bridge_client.py --port 8794 --display-id 0 observe
python workflow_session.py examples/navigation.json --validate
python workflow_session.py '<审阅后的计划.json>' --output work/run-001 --port 8794 --display-id 0
```

示例中的标题和控件文字是占位内容，必须按实际页面修改。`--validate` 不连接手机，但会校验引用的本地 WAV。完整[计划格式](docs/WORKFLOWS.md)包含：

- `click`：语义点击并等待新后置状态，可连续导航/提交。
- `select`：核对题目锚点、选择答案、回读 `checked/selected`；已选中的答案不重复点击。
- `word`：用已审阅、最长 20 秒的 WAV 完成校准后的 Pre 短词录音，再回读应用状态。
- `capture`：先确认专属采音就绪，再点击播放，等待结束条件并正常释放音频策略。
- `wait`：等待应用状态，无固定长睡眠。

音频步骤需要 `--uid <本次核对的应用UID>`。副屏短词还需要 `--capture-display-id <SurfaceFlinger 64位ID>`；不猜测主副屏映射。计划不支持任意 shell 命令、盲点坐标列表或未知结果自动重发。

程序只输出一次简短摘要，完整结果写入 `work/run-001/checkpoint.json`。中断后先读取实际题号/录音状态，重新编写剩余步骤；输出目录不可重用，防止盲目重放。需要让出进度查看时，在另一个终端：

```powershell
New-Item -ItemType File work/run-001/pause.stop
```

等进程退出并检查断点后再切屏。短词录音会先完成有界清理，暂停不等于立即中断音频。手机打开 U校园会移动同一个任务窗口，不能当作互不影响的第二份界面。

2026-11-10 修复了页面跳转时短暂 `no_active_window` 导致计划提前退出的问题：后置状态在原超时范围内继续只读等待。只有设备明确在动作派发前返回 `ui_changed/node_changed`，才重新核对锚点后有限重试；锁屏、外来窗口和未知点击结果仍停止。[该日耗时复盘](docs/BENCHMARKS.md#2026-11-10-实际耗时回归)显示当日整条流程比早期记录慢，不能把控件读取加速当作任务提速。

## MCP 与已有执行入口

`bridge_client.py --port 8794 --display-id 0 serve` 提供观察、点击、批处理和只读周进度工具 `ucampus_live_weekly`，复用同一连接。副屏使用已核对的显示 ID。[MCP 配置示例](codex-mcp.example.toml)

长时间录音和播放计划通过 `workflow_session.py` 运行。`ucampus_readonly.py --ui-dir work/current serve` 可读已有控件快照、研究摘要、周进度和训练历史。保存的数据带有 `cached` 和文件修改时间。

其他保留入口：

| 文件 | 用途 |
|---|---|
| `training_session.py` | 主/副屏整组跟读、完整句子清单、断点续录与 UID 数字输入 |
| `dialogue_session.py` | 已审阅 AI 回答列表、严格核对话轮；USB 隔离副屏已达到 10/10 |
| `audio_injection_trial.py` | 单次有界数字音频注入，默认 20 秒、显式最长 120 秒 |
| `target_audio_capture.py` | U校园 UID 专属采音与正常停止文件 |
| `screen_frames.py` | 可选视频帧复用、严格副屏映射 |
| `static_audit.py` / `dynamic/` | 用户自备 APK 静态分析与授权动态观察 |
| `usage_audit.py` | 统计指定本地日志时间段中的 token 元数据 |
| `training_worker.py` / `freeze_runtime.py` | 常驻执行、必要判断交接与固定版本副本 |

## 测试与量化

```powershell
python -X utf8 -m unittest discover -p 'test_*.py' -q
python -X utf8 -m unittest discover -s dynamic -p 'test_*.py' -q
node --test dynamic/test_cdp_observe.cjs dynamic/test_webview_probe.cjs
```

这些测试不操作手机。CI 执行同一套离线检查。[验证记录](docs/VALIDATION.md)区分历史真机结果、新代码离线验证和待验收项目。

```powershell
python usage_audit.py '<本地会话.jsonl>' --start '2026-11-04T12:00:00+08:00' --end '2026-11-04T13:00:00+08:00'
```

输入 token 中已包含缓存；审计另外列出未缓存输入。推理 token 不重复加入输出。它不读取账号凭据、不输出聊天正文、不估算价格，也不能将不同题型/调试负载直接比较成节省比例。

同一审计入口自动识别 Codex 与 DSH v4 日志并统一字段口径，不合并 PR 中含义不同的 `input_tokens` 实现。DSH 非零缓存写入暂不支持；未找到支持的用量记录时明确报错，避免把格式不匹配当作零消耗。

## 边界与来源

不上传 APK、反编译源码、课程答案、账号令牌、个人录音或原始会话日志。`work/`、音视频、密钥和构建产物默认忽略；分享前仍需检查 Git 暂存区。

本仓库仅发布本地工具源码、脱敏结论与合成测试夹具。参考了 [Mika](https://github.com/wangzan101/Mika) 的连接/界面复用和批处理思路，运行时复用 [scrcpy](https://github.com/Genymobile/scrcpy)。[第三方说明](THIRD_PARTY.md)；[APK 研究结论](docs/APK-ANALYSIS.md)。
