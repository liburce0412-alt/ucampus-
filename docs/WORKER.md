# 常驻执行与固定版本

`training_worker.py` 在一个进程里复用控制连接、已缓存的 base 转写模型和本轮 TTS 文件。模型只接收题意判断请求、阶段结果或异常；录音、选择和翻页留在本地执行。它不是题库，也不绕过平台状态校验。

## 准备一次运行

先用已有 Python 环境检查依赖，确认所选 USB 或无线设备、U校园 UID、桥接转发归属、副屏映射和实际录音布局。新入口使用仓库自带的运行时；不再从临时目录复制修改 USB 版本。

同一轮训练交接时，先读交接清单并核对仍在运行的设备、显示映射、桥和实际断点，复用已验证的解释器与工具路径。已有服务和副屏健康时不重建，不重复全套依赖扫描或通读无关源码。沙箱看不到进程或回环端口时，先按现有授权完成一次真实环境核验，不能直接推断设备已断开。副屏观察命令必须显式传 `--display-id`，省略会读取主屏。

口语 Session 与计划执行器的单次观察复用现有 3 秒只读等待。计划已有状态等待时，动画中的 `ui_changed_during_capture` 和暂时的 `no_active_window` 继续使用该步骤的原截止时间。锁屏、遮挡和结果未知的输入仍停止；不会因等待动画而重复点击或录音。

```powershell
python freeze_runtime.py work/runtime-run001
```

该命令只复制执行源码和技能脚本到新目录，记录文件散列，不复制音频、日志、密钥、账号或环境文件。后续改源码不会改变这个副本；运行前验证副本，执行中若依赖文件发生变化则停止。始终用副本内脚本的绝对路径启动，输出证据目录也必须全新。在旧工作目录用 `python -c` 导入时，当前目录会抢在 `PYTHONPATH` 前命中同名旧模块；必要的临时程序应先把副本路径插入 `sys.path` 首位，不能仅设置 `PYTHONPATH`。

```powershell
$env:UCAMPUS_RECORDING_SIZE = '1440x3200' # 仅在实际校准此布局之后设置
python -u work/runtime-run001/training_worker.py --week-root work/current-week --output work/current-week/run001 --uid <本次UID> --port 8794 --display-id <逻辑ID> --capture-display-id <SurfaceFlingerID> --xy <麦克风X> <麦克风Y> --option-bounds <左> <上> <右> <下> --display-unlimited
```

尖括号是必须替换的实测值，不是可直接运行的参数。新入口先验证录音尺寸配置、UID 与目标设备、桥接转发、显示映射和遮挡；它不会自行开启服务、改分辨率、改音量或切换账号。选项区域和麦克风坐标必须来自当前页面。当前 Pre 版只适用于已验证的 1440×3200 布局及词头位置区域，其他布局先校准。

`--display-unlimited` 仅用于本次拥有且没有 `--time-limit` 的 scrcpy 进程；任务结束仍要主动关闭。已有带时限副屏用 `--display-deadline '含时区的实际到期时间'`，执行器在阶段开始和判断等待期间检查余量，不让音频步骤跨越已知到期时间。不要把短时探针的退出时限用于整周训练。

## 每行一个 JSON 命令

通过保留 stdin 的交互终端会话运行；PowerShell 管道输完即 EOF 会触发暂停，不能用它伪装常驻会话。每次只有一个命令执行；不要同时再启动第二个手机执行器。

```json
{"command":"observe"}
{"command":"pre","capture":"已验证且正在增长的UID采音WAV绝对路径","enter":true}
{"command":"plan","plan":{"version":1,"steps":[{"action":"wait","before":[{"text":"当前实际页面文字"}],"expect":{"text":"实际后置状态"},"timeout":30}]}}
{"command":"transcribe","wav":"已有音频绝对路径","start":0,"seconds":30}
{"command":"close"}
```

Pre 的 `enter=true` 仅从尚未进入的导学页开始；已经在题内时必须用 `start` 指定本次题的已核对音频秒偏移、`start_at` 指定题号，不能重新进入或重播。单阶段最多七词。音频存在足够非静默内容、结束后才转写；唯一完整候选命中可自动选词，否则请求判断。释义始终请求判断；每次回答后重新核对题目，陈旧回答不能点到下一题。

选择项可能是复数、跟读页则显示词头，例如 `academies` → `academy`。执行器只接受相同词或基础规则复数对应，合成和录音守卫绑定平台当前词头；不规则词形及其他变化交回判断，不随意放宽页面身份。

词头在已校准的位置区域内必须唯一匹配所选词，控件本身不必占满整行；同区域的 `n` 等词性标签不匹配词头，不能算成第二个候选。2026-11-17 的实际页面暴露了旧 900 像素宽度条件及词性混入的问题，维护版按位置和词形匹配取唯一词头。保存后例句可能再次出现同一词；翻页前在每个新快照上核对标题区词头、跟读阶段和下一题按钮，不再要求词在整棵树里只出现一次，也没有放宽点击目标的唯一性。选项按区域读取完整三个候选，不按文本长短过滤简短释义。

请求和响应示例：

```json
{"type":"decision","request_id":"本次生成的ID","kind":"meaning","word":"example","choices":["选项甲","选项乙","选项丙"]}
{"request_id":"原样返回本次ID","choice":"B"}
```

收到 `decision` 后，直接依据上报词和选项作判断并写回这条短 JSON。执行器会再次核对请求 ID 与页面，外围不另开客户端读屏、截图、重新转写或逐步询问；只有信息不足或页面异常才补查。`events.jsonl` 中决策等待记录为 `kind=decision`、`decision_kind=meaning/heard`，等待时间包括外围调度，不能当成纯模型计算时间。

已确定的动作运行期间，在同一个工具调用里有界等待新判断请求、完成或错误；不要每次一秒空轮询后都返回模型。保持停止输入可响应，单次等待不超过 60 秒，不重发已交出的操作。

`plan` 使用[既有计划格式](WORKFLOWS.md)。多个已审阅选择/提交步骤可一次执行；只逐题解锁的页面仍按实际题目边界交出判断。`capture` 会复用同一转写模型，在播放期间分段转写，正常停止后保留末尾片段。`expect` 必须是实际播放后状态，不能使用只有答完全部题才出现的「进入Post-listening」。本机归零型播放器改用 `clock`，同时核对计时推进与剩余媒体时长，不能仅看归零。

在前一阶段结束前准备好下一段计划、转写模型和采音参数；可能自动播放的页面必须先确认采音 ready 与增长。播放按钮和结束条件已核对后立即执行，在播放期间读题、增量转写，不在 While 页重新搭建环境或长时间空采。Pre-watching 词表不是当前 `pre` 命令支持的听音选词页，应复用已校准的 `tap_turn` 页面/当前词守卫，不套用 Pre-listening 的固定守卫。

首次合成短词优先 SAPI，失败时复用 `UCAMPUS_FFMPEG` 或 PATH 中已有的 FFmpeg/libflite；不下载新工具。只有有效非空 PCM16 才成为缓存，已有 WAV 不覆盖。`speech_ready` 记录实际后端和准备耗时。

新建 `work/run001/pause.stop` 或关闭 stdin 会请求暂停（退出码 2）。正在进行的有界录音/采集先清理，断点记录在相应阶段目录。任何异常都会停止进程，恢复必须重新读取实机状态并准备新命令；不会自动重播未知结果的动作。关闭 worker 不等于关闭外部持有的副屏或采音进程，执行方仍按启动时的资源归属完成收尾。

USB 重连后重新核对同一设备、转发和显示映射；旧显示 ID 与采音 ready 文件不能作为存活证明。先核对平台已保存状态：任务内进度 100% 仍可能需要最后提交，周计数更新前不能重做整篇。旧采音缺少释放回执时保留失败记录，并在新连接上确认自有探针与音频策略已退出，再建立单路采音。

交接及上下文压缩后，按消息 ID 与时间核对最新用户指令和反馈是否已解决；必要时读取对应会话的用户原话。旧暂停记录不能覆盖后来明确的「继续」，旧耳机投诉不能被重复解释成新停止要求。新的停止仍优先执行；恢复时按平台当前断点，不按过时摘要重做或清理。

## 正文题组与断线核对

同一账号每周指定一个 `--week-root`，同周重连使用该目录下新的 `--output`。切换账号时另用周目录。执行器会复用该周已确认的课程身份和采音回执，只有可验证的同一课、同一次训练和同一段落才能复用现场材料。周目录保存在本机。按下面顺序，每行独立调用。

```json
{"command":"next_task"}
{"command":"review"}
{"command":"week_status"}
```

`next_task` 读取当前侧周计数，有未达标任务时使用唯一的「开始训练」或「继续训练」入口。当前侧已达标时检查另一侧，两侧都达标后返回 `week_met`。指定 `"kind":"listen"` 或 `"kind":"speak"` 可以只处理一侧。只查看当前任务用 `discover`，它可切到对应主页，保留已打开的练习。

在听力正文页，`review` 自动取出屏内已有题号、题干和选项，按阅读顺序与材料一起返回。它检查题组、段落与窗口在读前读后是否一致。若只显示第二题的前两个选项，返回这两个。滚动后可读下一组。已知的特殊版式仍可显式给出两个唯一文字锚点和材料路径。Pre 逐题页面沿用 `pre`。

材料默认在 `WEEK/materials` 找，也可用 `--materials` 指定课件目录或单个课程 JSON 导出。例如把同课英文字幕放在 `materials/listen/The train.en.vtt`。执行器也能读取当前课已经显示的原文、字幕及可识别的官方媒体引用。多段素材有歧义时核对当前段标识。可用文本和字幕满足本次读取时省去播放与转写。现场只有播放器时，先确认段落和可辨认的播放控件，等待目标 UID 采音就绪，再播放一次并保存回执。自绘播放按钮只有在当前布局已经量过时才传 `--player-bounds 左 上 右 下`。仅检查现有材料用 `{"command":"materials"}`，只读题组和现有材料用 `{"command":"review","prepare":false}`。

```json
{"command":"review","first":"可见的首个题干","last":"可见的末个选项","material":"D:/training/lesson.mkv","start":0,"seconds":90}
{"command":"weekly"}
{"command":"reconcile","checkpoint":"D:/training/run/stage-001/checkpoint.json"}
```

- 有本课 SRT、WebVTT 或带英文字幕的 MP4/MKV 时，可以在含 `capture` 的 worker `plan` 命令顶层加 `"material_mode":"deferred"`。采音照常保存，推迟模型加载。独立字幕可直接用作 `material`，也可用 `subtitle` 与同一时间轴的媒体配对。UID 采音的零点通常早于点播放，配独立字幕时用 `subtitle_offset` 指定字幕零点在采音中的实测秒数。未知偏移时使用采音自己的材料。
- 只有现场音频时用 `"material_mode":"grouped"`。播放中转写，先返回采音路径和时长。随后把该路径交给 `review`，它会核对 UID，复用同次采音的 `transcript.jsonl`。缓存只覆盖部分音频时，根据已处理的时间窗补转缺段，保留已识别的原句。录音短于缺段或补转没有识别出语音时，结果带 `unresolved_intervals`，题组交回核对。缓存损坏或缺段超过 32 处时转写整个请求区间。已有调用可继续用默认的 `inline` 接收完整分段文本。
- 同一 worker 再读同一本地媒体时复用流信息。后续题组的时间窗落在已经提取的英文字幕范围内时，直接取出对应句子。文件被修改或替换时重新读取，窗口扩展时更新字幕范围。
- 时间以秒计，一次可取 1 至 900 秒。字幕返回每句起止时间，`without_cues` 列出没有字幕的区间，其中也可能是静音。判断某道题缺少依据时，针对该段读取原音频。文件缺失、没有可用语音或页面过期时看 `needs_review`。需要解封装时使用 PATH 中的 ffprobe 和 FFmpeg，模型仍由现有本地 worker 复用。
- 重连后先读 `reconcile`。它只读一次当前页面，返回周计数、旧页面锚点和原计划后置条件的可见状态。旧断点缺少后置条件或控件不唯一时返回 `unknown`。确认具体提交记录时，在同一账号、课程侧和周次的历史中核对准确的任务 ID 与作答版本。部分历史里查不到记录时保留断点，避免重复提交。

绑定课程后的计划若中断，先发 `{"command":"recover"}`。它从同周目录读取原检查点，核实已完成的步骤或屏上出现的后置状态。核对最终提交可使用明确的任务 ID 和作答版本。结果未知时保留断点。历史可通过 `{"command":"history","kind":"listen","task_id":"0007","answer_version":2}` 查找，先检查本周保存的历史，再在已识别的同侧历史页有界翻页，默认最多 12 页。课程仍在进行时保留题面。只有标题时返回标题线索。

已有快照可从命令行或只读 MCP 复核。周进度支持 Android XML、完整控件 JSON、保存的文字行和单侧平台状态导出。只读 MCP 提供 `ucampus_discover` 和 `ucampus_history_pages`。同侧历史分页可放在 `history/listen/page-1.json` 等路径。

```powershell
python ucampus_readonly.py --ui-dir D:/training/saved weekly weekly.json
python ucampus_readonly.py --ui-dir D:/training/saved discover home.json --kind listen
python ucampus_readonly.py --ui-dir D:/training/saved history-pages --kind listen --task-id 0007 --answer-version 2
python ucampus_readonly.py --ui-dir D:/training/saved history history.json --task-id 0007 --answer-version 2
```

另可直接用 `bridge_client.py --port 8794 --display-id <已核对的副屏ID> weekly` 读当前平台页面。保存的周计数标记为 `cached:true`。平台只显示“已达标、总计 3 次”时，输出保留总数和达标状态，目标值留空。

## 记录实际收益

运行中可用 `week_status`，离线可用 `python week_audit.py work/current-week`。它合并同周多个 worker 的重叠时段，分别给出初始化、执行、恢复、调试、连续失败和未解决操作。提供 `--usage-log 本机用量日志` 后才按阶段时间窗计算 token。可按需要设置 `--max-active-seconds` 或 `--max-consecutive-failures`，到达阈值在下一次训练动作前暂停，仍可观察和核对。

题组事件另记材料来源、可见文字行数和核对结果。补转缺段时记录实际送进模型的音频秒数，读取内嵌字幕时记录是否命中已有索引。采音计划记录 `material_mode`。

`manifest.json` 记录运行文件版本、设备、显示 ID、初始化和首次模型加载耗时。`events.jsonl` 记录阶段起止、判断等待、短词动作及完成状态。历史核对与断点恢复默认计入 `recovery`，其余命令默认计入 `training`，另可显式标注 `"purpose":"debug"`。阶段总时长已包含判断等待。

用阶段起止时间调用 `usage_audit.py`。它自动识别 Codex 累计用量和 DSH v4 独立用量，将 `input_tokens` 统一为包含缓存的输入，另外列出未缓存输入与缓存输入。没有匹配格式、缺字段、总量不一致、单文件混合格式会明确报错；同一 DSH 请求用量值相同不代表重复。非零 DSH 缓存写入语义尚无可靠样本，暂时拒绝。不同路径的重叠日志仍需调用方避免重复输入。

比较同种任务和相同阶段，单列准备、恢复与调试。设备读取次数不是模型请求数，运行步骤完成不是平台周进度。先验收一组和一篇，再报告整体耗时/token；不把跨版本、跨设备的历史失败直接写成通用限制。

2026-11-10 候选已在真实副屏同一进程完成 observe、1 步只读计划和两段 10 秒已存音频转写，正常 close。完整 Pre/While、播放中分段转写与新 clock 条件目前仅离线测试，下一轮先验收一组和一篇；不要为验证而重做已经完成的课程。
