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
