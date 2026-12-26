# MMD4Unity 实测 · 第二阶段（按需加载、DLL 复用与延迟源码加载）

2026-12-26 · macOS arm64 · Winc 0.3.1030 · csharp-ls 0.28.0 · .NET SDK 10.0.300 · Unity 6000.6.9f1。所有测试在真实 MMD4Unity 工程上顺序执行，未修改工程内任何源码或 `.sln`/`.csproj` 文件。

## 问题拆解与关键观察

MMD4Unity 的 Editor 视图共 92 个 `.csproj`、**4,916** 个 `.cs` 文件，其中：
- `Assets/` 用户工程仅 2 个项目（`Assembly-CSharp` 25 文件、`Assembly-CSharp-Editor` 12 文件），合计 **37** 个文件；
- `Library/PackageCache/` 包工程占 90 个项目、**4,879** 个文件（占全部源码 **99.2%**）；
- 用户项目依赖的 51 / 54 个包项目在 `Library/ScriptAssemblies/` 下全部存在 Unity 已编译的 `.dll` 与 Portable `.pdb`（共 67 对）。

第一阶段 16.634 秒首次悬停耗时中，约 1.5 秒为 `.NET` / `MSBuildLocator` 启动，约 6.1 秒为 MSBuild 评估 92 个项目，约 9.0 秒为 Roslyn 解析并编译全部传递包项目源码与生成器；语言服务内存峰值达到 933.7 MiB。

## 架构方案

新增三个模块（普通非 Unity C# 工程及 `WINC_UNITY_LSP_MODE=full` 仍直接 `exec` 原生 `csharp-ls`）：

1. **工程图谱与影子解决方案（[workspace.py](workspace.py)）**：
   - 解析 `.sln` / `.slnx`，构建正反向 `<ProjectReference>` 依赖图、文件到项目索引与可编辑项目集（`Assets/` 及本地 `Packages/`）。
   - 在 `.local/solutions/<hash>/` 生成隔离的影子 `.csproj` 与 `Active.slnx`：将非活跃项目的 `<ProjectReference>` 改写为指向 `Library/ScriptAssemblies/<AssemblyName>.dll` 的 `<Reference>`，并补齐完整传递依赖闭包以防 `CS0012`，同时剔除无用 `<None>` 项。
   - **过期 / 缺失 DLL 保护**：若目标 DLL 不存在、早于其任一可编辑源码文件时间戳，或关联文件在编辑器中处于未保存脏状态，则自动回退为源码 `<ProjectReference>`，不复用过期元数据。实测中即捕获到一阶段 UI 测试触碰过的 `MmdSampler.cs` 新于 `Assembly-CSharp.dll`，自动避免了错误复用。
2. **纯 Python ECMA-335 类型索引（[metadata.py](metadata.py)）**：
   - 仅在首次遇到 `csharp:` 反编译 URI 时按需解析 `Library/ScriptAssemblies/*.dll` 的 `TypeDef` 表（实测 67 个 DLL 共 8,965 个类型仅需 **16.0 ms**，按 `(mtime, size)` 缓存），零外部依赖、零启动开销。
3. **非阻塞并发 LSP 编排代理（[proxy.py](proxy.py)）**：
   - 采用非阻塞异步请求多路复用 + 线程池后处理，彻底消除 `semanticTokens`/`inlayHint`/`codeLens` 对打字态 `didChange` 与 `completion` 的队头阻塞；`$/cancelRequest` 在读取线程 0 ms 立即透传给子进程，及时中止过期分析。
   - **60 ms 主动推送诊断**：对 Winc 隐藏 `diagnosticProvider` 避免 300 ms `EDIT_DELAY` 双轨拉取，改为在 `didChange` 后 60 ms 防抖（`didSave` 0 ms）异步拉取诊断并主动推送 `textDocument/publishDiagnostics`，实测错误上屏与清除从 ~1 秒降至 **~100–210 ms**；同时仍保留对显式 `textDocument/diagnostic` 请求的完整兼容。
   - 对比实测：`csharp-ls 0.28.0` 的 `workspace/didChangeConfiguration` 不触发重载，`workspace/didChangeWatchedFiles` 含内置 5 秒防抖（实测 5.61 秒）且会丢失未保存内存修改；代理层在需要晋升程序集时透明重启子进程 `csharp-ls` 并重放所有已打开文档（支持 UTF-16 中文与 Emoji 增量编辑），实测仅需 **2.0–2.4 秒** 且自动回收旧堆内存。
   - 晋升触发条件：打开延迟项目 `.cs` 文件（`didOpen`）；`definition` / `typeDefinition` 命中延迟项目类型时自动晋升并返回真实 `file://` 源码位置（对 `UnityEngine.*` 等无本地 `.csproj` 的引擎 DLL 过滤 `csharp:` URI 以保证 Winc 安全）；`references` / `implementation` / `prepareRename` / `rename` 先查询声明程序集，再按反向依赖闭包 `reverse_closure(decl) ∩ editable_projects` 自动补齐所有可能引用它的可编辑项目。
   - 顺带支持 `workspace/didChangeWatchedFiles` 监听 `.csproj` / `.sln` / `.slnx` 与新增删除 `.cs` 文件，实现自动同步而无需手动重启语言服务。
5. **Unity & C# 补全增强（[completion.py](completion.py)）**：
   - 在 `MonoBehaviour` / `ScriptableObject` / `Editor` 等类成员声明作用域自动提供 197 条 Unity 生命周期方法代码片段（如 `void Awa` → `Awake()` 完整方法体 + 官方说明）；
   - 按首字母分桶索引 `.NET` 常用 BCL、`UnityEngine/Editor.CoreModule` 与全部 `Library/ScriptAssemblies/*.dll`，支持前缀及驼峰缩写（如 `StringBuil`、`SRF` → `ScriptableRendererFeature`）匹配未导入类型，通过 `additionalTextEdits` 自动插入 `using`；
   - 按成员/局部符号优先重排 `sortText`（如 `transform` 排在全局类 `TrackedReference` 之前），对成员访问与完整结果设置 `isIncomplete: false` 以激活 Winc 0 ms 本地筛选，并清洗 `completionItem/resolve` 文档卡片。
4. **Winc 专用 Hover 文档增强（[hover.py](hover.py) + [data/unity_annotations.json](data/unity_annotations.json)）**：
   - 严格适配 Winc `v0.3.1030` 悬停卡片的 4 种有效渲染元素（`csharp` 围栏代码块、`---` 分隔线、可点击 `[文](url)` 链接与列表），彻底剥离空描述参数（如 `- ``value``:`）与无效果的加粗/斜体/表格语法。
   - **零反编译、零重启补全**：对 `Assets/` 源码符号直接读定义处声明头、命名空间与程序集；对未晋升的 `Library/ScriptAssemblies/*.dll` 包符号按需从 `Library/PackageCache/` 对应 `.cs` 提取完整声明与 `///` 文档注释；对 `UnityEngine.*` / `UnityEditor.*` 核心 DLL 通过两级懒加载的 ECMA-335 元数据读取修饰符与枚举常量值（如 `CameraType.Reflection = 16`），全程不触发 `csharp-ls` 200–416 ms 的反编译与子进程重启。
   - 引入锁定 commit 的开源上游元数据（`JetBrains/ExternalAnnotations` MIT 与 `JetBrains/resharper-unity` Apache-2.0，见 [data/NOTICE.md](data/NOTICE.md)，不依赖本机 Rider），补齐 `[Pure]`/`[NotNull]` 等外部注解、`MonoBehaviour.LateUpdate` 等 191 条生命周期说明，以及按 `ProjectSettings/ProjectVersion.txt` 拼接的版本感知 Unity `ScriptReference` 链接与可点击 `[Source: File.cs](file://...)` 直达链接；解析异常静默降级至原始 `csharp-ls` 返回值。

### 加载模式（`WINC_UNITY_LSP_MODE`）

- `auto`（默认）：包项目一律复用预编译 DLL 并按需晋升；当可编辑项目数 ≤ 4 且源码 ≤ 300 文件时直接加载全部可编辑项目，大型多 asmdef 工程则自动切换为按首个打开文件延迟加载非活跃用户程序集。
- `lazy`：强制仅按首个打开文件加载单个活跃项目，其余用户程序集与包项目全部延迟加载并在引用查找 / 跳转 / 打开时按需晋升。
- `editable`：加载全部可编辑项目，延迟全部包项目。
- `full`：第一阶段全量 92 项目基线模式（不经代理）。

## 同机顺序实测对比

在 MMD4Unity 上以同一 [benchmark.py](benchmark.py) 顺序执行三组对照（RSS 为 `proxy` + `csharp-ls` 完整进程树）：

| 指标 | `full`（基线 92 项目 / 4,916 文件） | `auto`（默认 2 项目 + 90 DLL） | `lazy`（1 项目按需晋升） |
|---|---:|---:|---:|
| 首次正确悬停 | 14.013 s（一阶段 16.634 s） | **2.323 s**（-83.4%，6.0×） | **2.162 s**（-84.6%，6.5×） |
| 进程树总 RSS | 877.9 MiB | **405.2 MiB**（-53.8%） | **341.1 MiB**（初始）/ **404.8 MiB**（晋升后） |
| 悬停热中位数 | 0.41 ms | **0.37 ms** | **0.36 ms** |
| 补全热中位数 | 1.50 ms | **1.83 ms** | **1.83 ms** |
| 定义跳转热中位数 | 0.22 ms | **0.29 ms** | **0.29 ms** |
| 首次 `Curve` 跨程序集引用 | 186.12 ms（6 处） | **172.58 ms**（6 处） | 2,043.15 ms（含晋升 Editor → 6 处） |
| 引用查找热中位数 | 3.88 ms | **1.51 ms**（2.6×） | **1.49 ms**（2.6×） |
| 诊断热中位数 | 17.56 ms | 21.74 ms | 23.48 ms |

## 五项端到端场景验证（[verify_phase2.py](verify_phase2.py)）

1. **`auto` 全量用户诊断 + URP 按需 F12 晋升**：全部 37 个 `Assets/` `.cs` 文件诊断 **0 误报**（总 RSS 441.2 MiB）；`ScriptableRendererFeature` 通过预编译 DLL 悬停 19.2 ms；对其 F12 自动仅晋升 `Unity.RenderPipelines.Universal.Runtime` 并跳转真实 `Library/PackageCache/.../ScriptableRendererFeature.cs`（2.43 s，晋升后总 RSS 398.1 MiB）；对引擎 DLL `Mathf.Clamp01` 的 F12 安全返回空列表、不泄漏 `csharp:` URI。
2. **`lazy`（Runtime → Editor）未保存中文+Emoji 跨晋升保留**：仅加载 `Assembly-CSharp`（2.087 s，341.3 MiB），在 `MmdSampler.cs` 内存中插入 `/* 中文🚀 */ ` 并将 `Clamp01` 改为 `Clap01`，查 `Curve` 引用自动晋升 `Assembly-CSharp-Editor` 并返回全部 6 处引用（含 `MmdReader.cs`），重载后 `CS0117` 诊断保持完整，UTF-16 增量还原后恢复 0 错误。
3. **`lazy`（Editor → Runtime）过期 DLL 保护与反向跨程序集引用**：仅打开 `MmdReader.cs` 时自动识别 `Assembly-CSharp.dll` 过期并加载源码，`VmdAsset` 跳转 `VmdAsset.cs`、查找引用返回 Runtime + Editor 共 28 处，`new Curve` 构造函数返回 4 处。
4. **`auto` 直接打开 `Library/PackageCache/` 源码**：`didOpen` 打开 URP 源码文件自动晋升并完成悬停（2.31 s）。
5. **工程文件变更自动同步**：向 `workspace/didChangeWatchedFiles` 推送 `.csproj` 变更后 2.14 s 内完成工作区重扫与热切，无需重启外层语言服务。
6. **7 类目标符号 + 生命周期 Hover 增强**：`Mathf.Clamp01`（含 `[Pure]`、无空 `Parameters:`、带 `6000.6` `ScriptReference`）、`Mathf.Clamp`（含完整参数与 `Returns:`）、`Curve`（完整 `public struct Curve` + `Assembly-CSharp` + `VmdAsset.cs` 链接）、`MmdOutlineRendererFeature`（完整继承链 + 摘要）、未晋升 URP DLL 符号 `ScriptableRendererFeature` 与 `EnqueuePass`（完整声明 + 包源码 `///` 摘要 + `Library/PackageCache` 源码链接）、`CameraType.Reflection`（含枚举值 `16` + 摘要 + `ScriptReference`）以及 `MmdAnimator.LateUpdate`（生命周期说明 + `ScriptReference`）全部通过，热 hover 中位数 **0.2–0.4 ms**，进程树总 RSS **400.4 MiB**。
7. **实时编辑态推送诊断、Rider 风格补全与 P0/P1 性能优化**：
   - 推送诊断独立至单飞通道并在新 `didChange` 到达时即时 `$/cancelRequest` 取消在途旧诊断；`UnityWorkspace` 改为正则扫描 + `normpath`（冷启 `auto` 降至 **2.05–2.20 s**、`lazy` 降至 **1.967 s**）；ECMA-335 改为单类型按需解码并解析 `#Blob` 成员签名（Python 追踪内存减半至 **14.4 MiB**，未晋升 URP 首悬停压至 **1.4 ms**）；消除单次按键 136 次 `stat()` 并为全部缓存加 LRU 封顶。
   - 在 `MmdOutlineRendererFeature.cs` 第 40–41 行实测：`ren` 耗时从 309.6 ms 降至 **93.8 ms**（`isIncomplete=False`，#1 `renderer: ScriptableRenderer`、#2 `renderingData: RenderingData`）；`renderingData.` 仅 **38.3 ms**，全部 8 个自身字段/属性带精确类型置顶、`Equals`/`GetHashCode`/`GetType`/`ToString` 带签名沉底；链式 `renderingData.cameraData.` 仅 **23.5 ms**（46 个成员全带类型）。

## 已知边界

- 对未在 `Assets/` 或 `Library/PackageCache/` 的引擎核心 DLL（如 `UnityEngine.CoreModule`）不生成本地源码链接，仅提供版本感知的 `ScriptReference` 链接；若未来有需要可再按需扩展。
- 从用户代码对引擎/包符号执行查找引用时，默认保证覆盖全部可编辑用户程序集，不主动展开全部 90 个第三方包以控制内存上限。
- 诊断在 `auto`/`lazy` 模式下热中位数比 `full` 略多约 4 ms（21.5 ms vs 17.6 ms），人眼不可感知，但后续若引入自有轻量分析宿主可进一步压低。

## 第 42 行补全回放与修复（2026-12-26）

使用 Antigravity 对话 93a489d9-7768-4864-8951-4353b4e8bad1 中的六段原始 Python 脚本，在修改前（528384a）和修改后分别运行。目标是 MMD4Unity 的 MmdOutlineRendererFeature.cs，在内存中插入第 42 行。见[前后记录和附加验证](results/completion_replay.txt)。记录里将用户主目录缩写为 ~，省略候选的随机 data 标识。原脚本留在本机 .local/replay/，从仓库根执行时设置 PYTHONPATH 为仓库根。

| 原脚本 | 验证对象 | 修复前 | 修复后 |
|---|---|---:|---:|
| 336 | 编辑后并发请求，读到补全结果 | 430.2 ms | 37.5 ms |
| 322 | 单独请求 renderingData. | 56.3 ms | 53.3 ms |
| 322 | 单独请求 renderingData.perObjectData. | 30.1 ms | 28.7 ms |
| 326 / 322 | 19 项中 7 个实例方法的排序位置 | 13–19 | 1–7 |
| 342 | 输入 r / re / ren，return 的模拟名次 | 149 / 113 / 146 | 5 / 5 / 3 |
| 342 | 同样三个前缀，RenderingData 的模拟名次 | 89 / 53 / 24 | 10 / 9 / 7 |
| 342 | 同样三个前缀，RenderPassEvent 的模拟名次 | 101 / 65 / 36 | 12 / 11 / 9 |

- 336 按发送顺序等待请求并计时，数字是这一批操作的完成上界。单独的未标记 codeAction 因等待停键，从 695.1 ms 增至 954.2 ms，均返回 2 项。343 直连 csharp-ls 绕过代理，最终一轮不取消与主动取消时分别为 832.7 和 20.3 ms。另用 priority.py 在停键 450 ms 后发起代码操作，10 ms 后请求补全并在接收线程计时。六次后台或未标记操作均收到取消，热补全为 2.2–13.7 ms，显式手动操作返回 2 项。
- Winc 0.3.1030 的自动与手动操作均可能缺少 triggerKind，且同位置缓存空结果。明确自动的请求在编辑后 400 ms 内返回空列表；未标记请求延后至停键，期间如有更新或补全会被取消，手动操作也可能受此影响。明确手动的请求直接转发。单独的修复计算没有加速。
- 337 检查真实 Unity 程序集。数值强转保留在成员列表末尾。文件内类型按标识符做启发式加权。Winc 先按匹配强度再按 sortText 排序，只提升关键字仍会让 ren 对应的 return 落在第 143 位。因此拥挤列表对共享前两个字符的关键字缩写追加搜索别名，保持原始插入内容。readonly 在直连结果中也不存在，没有虚构候选。
- 此处验证的是 LSP、元数据和 Winc 排序模拟。没有重新测量 GUI 帧时间。首次输入 r 为 246.2 ms，自动补全还受 Winc 客户端的 120 ms 防抖影响。回归通过 25 项单测、benchmark.py 及 verify_phase2.py 全部七个场景。

### 上下文补全与选择记忆

- 点号增量编辑时预取一次 Roslyn 成员列表，仅在相同文档、版本、位置、触发字符、服务实例下复用。下一次编辑会取消尚未认领的请求。编辑后推送诊断从 60 ms 调整到 320 ms，保存仍立即调度。
- 会话级选择记忆、局部引用和简单赋值类型重排不依赖外部模型或持久化数据库。方法调用、变量、条件、循环、Unity 日志与枚举模板需要客户端声明 snippetSupport。
- 见[界面实测与覆盖边界](results/gui-completion-replay.md)和[增量回放脚本](verify_completion.py)。上一轮的首选顺序只代表当时会话，不能作为固定规则。

### 连续输入竞争与防抖优化（不修改 Winc 本体）

通过对 Winc 0.3.1030 真实会话时序（`events.log`）与源码（`completion.rs`、`semantic.rs`、`files.rs`）对齐分析，定位并修复了五个真实并发瓶颈：

1. **原子保存误触发整进程重启**：macOS 下 Winc 原子保存会经 `files.rs` 上报 `FileChangeType.Created (1)`，原 `proxy.py` 对所有 `.cs` 的 `type in (1, 3)` 直接 `_reload_from_disk()`，导致每次停顿 1 s 自动保存后重启冷 `csharp-ls`。现改为仅对未追踪的新 `.cs` 或磁盘已不存在的删除事件重载，并跳过已打开文档的冗余文件监听通知。
2. **多字符合批 `didChange` 绕过预取 & 成员预取跨前缀复用**：真实 Winc 将快速连击合批进单次 `didChange`（`len(changes) >= 2`，每项单字符插入）。现支持连续单字符合批提取；成员访问（`.` / `.p`）立即启动预取并按 `(uri, line, dot_col, receiver)` 在 `.p` → `.pe` → `.per` 期间复用，不再中途反复取消重算（若原始响应含 `textEdit` 或报错则自动回退实时查询）。
3. **补全优先调度（避让装饰性请求）**：Winc 在编辑后 +70 ms 即发出 `semanticTokens/range`（早于 +120 ms 的 `completion` 50 ms），随后紧接 `semanticTokens/full`（+180 ms）、`documentSymbol`（+240 ms）、`inlayHint`（+300 ms）。代理现于编辑静默窗（220 ms）或补全/预取在途期间暂存这些装饰性请求，补全返回后立即统一放行（客户端取消的直接本地回 `-32800`），避免抢占 `csharp-ls` 且不触发 Winc `lsp_semantic_failed` 退避。
4. **`completionItem/resolve` 有界 LRU 缓存（128 项，随 generation 清空）**：消除 Winc 弹窗高亮 resolve 后、按 Tab 接受瞬间再次 resolve 同一候选项造成的 30–50 ms 阻塞。
5. **加载后静默预热 `CompletionService`**：`Finished loading solution` 后在诊断工作线程触发一次可被用户输入即时抢占取消的补全预热。

在 `MMD4Unity` 上复现真实 Winc 并发流量（`python3 benchmark_typing.py "$HOME/Documents/Unity/Project/MMD4Unity" --rounds 8 --winc-contention`，详见[竞争回放数据](results/winc-contention-replay.txt)）：

| 场景（含 120 ms Winc 客户端防抖） | 优化前（Codex 中段） | 优化后（当前 `proxy.py`） |
|---|---:|---:|
| 保存后合批 `ren` 首次 / RPC | 2,001.7 ms / 1,875.5 ms | **209.6 ms / 81.4 ms** |
| 保存后合批 `ren` 热态中位数 / RPC | 159.2 ms / 30.7 ms | **134.3 ms / 4.4 ms** |
| 合批 `renderingData.per` 首次 / RPC | 157.9 ms / 27.7 ms | **132.3 ms / 2.1 ms** |
| 合批 `renderingData.per` 热态 / RPC | 133.6 ms / 3.8 ms | **130.7 ms / 0.9 ms** |
| 合批 `perObjectData.hasf` 热态 / RPC | 130.8 ms / 0.9 ms | **130.1 ms / 0.8 ms** |
| Tab 重复 `completionItem/resolve` | 33.4 ms → 12.2 ms | **43.2 ms → 0.1 ms** |

- 边界：Winc 0.3.1030 的 `DEBOUNCE = 120 ms` 在 `completion.rs` 中写死（仅 `Ctrl+Space` 手动触发或弹窗已打开后的 `isIncomplete: false` 本地过滤可跳过）；在不改 Winc 本体的前提下，后端 RPC 已被压至 **0.8–4.4 ms**（总耗时逼近 120 ms 理论下限），但仍不可能凭代理层压低到本机 Rider 的 75 ms 以下。
- 回归：37 项单测全部通过（51 ms），`verify_completion.py` 与 `verify_phase2.py` 7/7 场景全通过，`MmdOutlineRendererFeature.cs` 校验与原件一致（`3f2ff1ba4df01919fc6826479cc7b628ca3fa75d`）。
