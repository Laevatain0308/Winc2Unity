# S2 · ShaderLab 统一分析核心实验

**决策：分阶段重构。** 优先把 Program 作用域、共享 include 的分析环境、活动声明和定义映射收敛到 ownself 的 Guarded 路径。保留现有 Winc 协议、工程发现、反向索引和 DXC 验证，等新路径能承担相应职责再删重复逻辑。暂缓整套 C# 替换。先单独修复消息帧取消问题，避免把通信失败误判为语义错误。

## 样本与边界

macOS arm64，.NET SDK 10.0.300，Winc2Unity b105267，ownself dc7c622 + 仓库 [S1 补丁](shader-lsp/shaderlab-ls.patch)。MMD4Unity 9056a53、LaevatainRenderPipeline 8c7222e，真实 Shader 和头文件的字节哈希保存在各结果中。打开原文件，编辑走内存覆盖，未改 Unity 资产。真实样本采用 DepthOnly 的 vertex，桌面 D3D11。两项工程测试都打开 shader 和 hlsl。没有重新测 Rider。

| 路径 | 分析方式 |
|---|---|
| S1 | 现有 Rust Release + 部署的 ownself + 可用的 DXC，显式选中头文件的 DepthOnly |
| S1-F | 保留 Rust 二进制，在隔离构建中仅改变 ownself 写帧的取消时机 |
| Native | 同一套已打补丁的 ownself 直接走公开 LSP、全局 setAnalysisVariant。无 Rust 投影或明确的头文件宿主选择，未手补前置 include |
| Guard | C# 直接引用部署 DLL。DocumentAnalysis → HlslEntryPlan → RoutedHlslEntry → GuardedLookup，取当前 Program 的有序源码段，按原 URI、UTF-16 偏移查询 |
| Compose | 同样的 Program 与宏输入，PreprocessedEntry → ComposedHlsl → Binder。在两项真实工程预处理失败，未计入性能排名 |

直调由实验调用方给出 Shader 及 pragma 所在位置、入口名和变体，按区间选 Program。入口跳转由实验适配器匹配该 Program 的函数声明并映射原文，普通成员使用库查询。未实现工程消费者发现、选中状态持久化或完整 LSP。Native 的行为只代表这个双文件工作负载，不能和 [S0](Shader-S0.md) 的单文件及手动注入场景等同。S1-F 和 Guard 都采用用例指定的调用方，后者没有把完整项目常驻内存。

## 正确性

| 项目 | S1 / S1-F | Native | Guard | Compose |
|---|---:|---:|---:|---:|
| 两个同名 Vert，含文件顶部插行后重查 | 2/4 | 0/4 | 4/4 | 4/4 |
| 同一头文件 A → B → A，成员集合和唯一声明同时正确 | 0/3（S1-F） | 未测 | 3/3 | 未测 |
| 真实 MMD / LRP 入口 | 2/2 | 0/2 | 2/2 | 0/2 |
| 变体回切时已有标识符处的精确成员集合 | 8/8 | 2/8 | 8/8 | 0/8 |
| 活动成员唯一目标 | 12/12 | 12/12 | 12/12 | 无可用模型 |
| 关闭分支后无目标 | 9/9 | 9/9 | 9/9，均为 UnsupportedContext | 无可用模型 |

MMD 依次为关、Alpha、关。LRP 依次为关、Alpha、Alpha+Parallax、Parallax、关。每态核对固定字段、uv，LRP 再核对 viewDirTS。目标按文件名、零基行和 UTF-16 列匹配，要求无多余候选。样本内目标文件名可区分。Guard 在关闭位置返回空，不能由此推出已具备可靠的非活动分支标记。字段集合比较去重后的 S1/Native 标签与 Guard 返回的排序字段。

- [同名入口与宏隔离](results/shader-s2/contexts.json)中 S1 两次把 A 跳到 B，B 继承 A 的 LOCAL_FLAG，顶部插行后 selected 仍指 B:24，active 回到 A:9。直调两路径都保留共享宏、隔离局部宏。按位置重查不证明手动选择能跨编辑持久化。
- [共享头文件](results/shader-s2/shared.json)中仅切换调用方。S1-F 同时给出 fromA 和 fromB，baseField 跳到两处。Guard 每次只命中一处。核心收益来自把 include 前已经执行的宏纳入查询。
- RED 与 BLUE 同组双选时，S1 两者都生效，Guard 和 Compose 都拒绝冲突。仍需在适配层保留用户请求，按组推导实际宏、默认项与受抑制项。
- Compose 在两个工程报 Invalid conditional macro name。最小样本给 #ifndef X 加尾注释就从成功变为失败，Guard 两者均接受。工程依赖中找到同型指令，未逐条修改第三方头文件验证所有阻断点。
- [真实输入恢复](results/shader-s2/recovery.json)向函数内插入一条未完成的成员访问，在 A → 关 → A 中检查完整集合。S1-F 为 6/6，Guard 裸点为 0/6。在只供补全的副本上给点后插入 __s2_cursor，光标仍在标识符起点，Guard 恢复到 6/6。另一个直接替换现有字段的样本中，.u 在两个项目均可获得 uv。占位副本需要隔离诊断和位置映射，暂未验证嵌套调用或宏参数中的恢复。

## 连续查询暴露的传输故障

每项先预热 6 次，再统计 30 次。固定字段一直存在。下表是切换后固定字段 F12 成功次数，及随后在同一进程中只改尾注释的命中次数。

| 路径 | MMD 切换 / 编辑 | LRP 切换 / 编辑 |
|---|---:|---:|
| S1 首轮 | 5 / 0 | 10 / 0 |
| [S1 独立复跑](results/shader-s2/replay) | 0 / 0 | 11 / 0 |
| [S1-F](results/shader-s2/frame) | 30 / 30 | 30 / 30 |
| [Native 成功复跑](results/shader-s2/native) | 30 / 30 | 30 / 30 |
| Guard | 30 / 30 | 30 / 30 |

一次 Native 初测收到非法 JSON 而中止，表内为单独复跑。S1 的管道探针在预期正文处观察到下一个 Content-Length。独立 [FrameProbe](experiments/s2/FrameProbe.cs) 在写完帧头时触发取消，原 DLL 留下两个连续帧头，控制版能读到两份完整正文，见 [原始帧](results/shader-s2/frames.jsonl)。工作线程的写锁不能确保取消后半帧完整。S1 将部分后端错误折成空结果，见 [main.rs](shader-lsp/src/main.rs#L708)。首次失效的确切触发点有波动，不能认定每个失败请求都来自同一个原因。

[控制构建](experiments/s2/frame-control.sh)在第一笔写入前检查取消，然后完整提交帧。没有安装到生产环境。正式实现应额外处理通道阻塞、断流和重启后的文档恢复。S1-F、Guard 和 Native 另在计时区间外对每次切换核验 uv 有无，共各 60/60。

## 性能与内存

单位为毫秒，P50 / P95。一个项目与引擎组合使用一个新进程，顺序为正确性、热查询、切换、编辑。计时从 Python 发请求到获得并归一化固定字段定义。切换在 Alpha 开关间交替，编辑在头文件末尾改变一条注释，使用全文同步。Guard 通过本地逐行 JSON 调用，热查询复用当前模型，切换和编辑都重建一个 Program。LSP 走正常协议。编辑时间包含发送新正文，排除等待异步 DXC 完成。P95 为最近秩，单轮 30 个样本不作显著性推断。

| 工程 | 路径 | 热 F12 | 切换 + F12 | 编辑 + F12 | 最大采样 RSS / 末次 RSS (MiB) |
|---|---|---:|---:|---:|---:|
| MMD | S1-F | 2.79 / 11.23 | 184.06 / 238.38 | 181.29 / 212.71 | 301.0 / 297.0 |
| MMD | Native | 3.72 / 8.41 | 177.65 / 221.57 | 178.84 / 187.99 | 625.5 / 289.0 |
| MMD | Guard | 0.45 / 2.98 | 138.32 / 196.78 | 139.06 / 165.58 | 291.6 / 241.2 |
| LRP | S1-F | 1.59 / 1.88 | 70.88 / 89.99 | 58.01 / 66.25 | 200.6 / 200.6 |
| LRP | Native | 1.53 / 2.24 | 67.48 / 85.37 | 61.21 / 69.87 | 422.6 / 221.9 |
| LRP | Guard | 0.19 / 0.23 | 70.19 / 95.63 | 54.60 / 62.89 | 156.3 / 156.3 |

- 原 S1 热查询 MMD 2.61 / 2.95、LRP 1.72 / 2.06。最大采样 RSS 分别为 453.4、239.2 MiB。后续大量失效，故用 S1-F 比较有效结果成本。
- RSS 来自 ps，主进程与当时所有子进程相加，共享页可能重复计入。采样点为入口后、正确性后、三个计时阶段后、再空闲约 600 ms 后。非峰值追踪。Guard 缺少工程反向索引、完整 LSP 和 DXC，差值不能当作上线节省量。
- 从启动到首个入口结果，MMD 的 S1-F / Guard 为 99 / 408 ms，LRP 为 119 / 227 ms。S1 的入口特判无需提前生成完整语义模型，不能用这项比较推断完整就绪时间。
- Guard 当前线程托管分配中位数（GC.GetAllocatedBytesForCurrentThread，排除外层 JSON 序列化）按热查询、切换、编辑排列，MMD 为 0.318、78.61、81.46 MiB，LRP 为 0.136、37.19、37.04 MiB。分配量与常驻内存不同。没有测 S1 同口径分配，未把子进程 RSS 当作分配量。

## 实施顺序

1. 先修消息帧完整性，增加连续输入和取消回归，保留 DXC 与当前工具栏。此项可独立发布。
2. 按 Program 接入 Guard。ShaderLab 由位置定位，头文件由反向索引提供调用方。入口声明、字段补全、F12 和来源映射共享同一个模型。冲突关键字在调用前归一化。先用现有路径兜底未支持的查询，禁止将两个环境的候选集合并。
3. 只缓存有界的活跃模型，依赖版本变化时失效。把裸点恢复、跨文件未保存修改、双标签反向切换、片段阶段、非活动区、诊断和全工程常驻开销纳入下一轮。只有在同职责下复核内存和延迟、通过 S1 回归后再决定是否移除 Rust 编排层。

## 复跑

在 Winc2Unity 根目录执行。需要现有 Release Shader LSP、.tools/ownself、.local/s0/own 的指定提交和两个项目。UNITY_PROJECTS 可覆盖默认项目父目录。--rss 需要允许读取 ps，省略后只测功能和计时。建议使用新输出目录保存新样本。

```bash
dotnet build experiments/s2 -c Release
bash experiments/s2/frame-control.sh
dotnet experiments/s2/bin/Release/net10.0/S2.dll --frame .tools/ownself/ShaderLab.LanguageServer.dll .local/s2-backend/ShaderLab.LanguageServer.dll
python3 -B experiments/s2/run.py --rss --engines s1 guard compose --out .local/s2-run
python3 -B experiments/s2/run.py --rss --engines native --out .local/s2-run/native
python3 -B experiments/s2/run.py --engines s1 --out .local/s2-run/replay
export S2_WORKER="$PWD/.local/s2-backend/ShaderLab.LanguageServer.dll"
python3 -B experiments/s2/run.py --rss --engines s1 --out .local/s2-run/frame
python3 -B experiments/s2/shared.py
python3 -B experiments/s2/recovery.py
unset S2_WORKER
python3 -B experiments/s2/check.py
```

最后一条命令复核仓库已记录的 [原始数据](results/shader-s2)，不覆盖结果。
