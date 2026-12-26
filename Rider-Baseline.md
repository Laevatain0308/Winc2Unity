# 以本机 Rider 为准的 Unity 验收与选型

2026-12-26 · macOS arm64 · Rider 2026.2.1（RD-262.9437.287）· Unity 6000.6.9f1 · Winc 0.3.1030

## 决策

以同一工程、同一操作、同一上下文的正确结果为准。Rider 用来确定要覆盖的工作流，Unity 编译、导入和序列化结果用来裁决分歧。Winc2Unity 不依赖 Rider 进程、Rider 私有协议或第三方 Winc 桥接包。已生成的 Rider 工程文件只作第一轮对照输入。当前没有任何第三方语言服务器通过全部准入测试。

本机证据来自 Rider 的 Resources/product-info.json、plugins/rider-unity、UnityBundle 等资源、Rider2026.2 启动日志、MMD4Unity 的 .idea 运行配置、工程清单与包源码。日志确认 Unity Support 和 Texture visualizer for Unity debugger 已加载，后端识别了 Unity 6000.6.9。运行配置有 Editor、Unity 调试和设备 Player 条目。没有逐个操作 Rider UI 或连接调试器。下表的“本机”指能查到模块、命令、配置或日志，“文档”指厂商描述，“扩展”指额外需求。各行最后一列均为待执行验收，不能据此宣称已经对齐。

## 功能验收矩阵

| 范围 | 依据 | 在同一工程中对照的操作与成功条件 |
|---|---|---|
| 工作区与 Unity Explorer | 本机、文档 | 从 Unity 双击定位到行列，切回 Unity 定位资源。区分 Assets、Packages、外部包与生成目录，包缓存可导航且避免意外编辑 |
| 工程模型 | 本机、文档 | 新增、移动、删除脚本，切平台并更改 asmdef 引用、版本宏和 Editor 限制。记录引用、生成器、分析器和诊断何时刷新，不能靠重启恢复 |
| C# 编辑 | 文档、精简实验 | 输入成员、参数和泛型，比较首项排序、XML 文档、自动 using、定义、实现、引用、代码修复、重构预览和撤销。包含未保存文本、中文与 emoji |
| Unity 代码理解 | 文档 | 生成消息方法，故意写错签名；对比生命周期、协程、SerializeField、隐式使用及空值检查，确保普通同名方法不受影响 |
| 性能与 Burst | 本机、文档 | 同一调用分别放入 Update 热路径和初始化路径，检查性能提示；在 Burst 上下文放入不支持的操作并对照 Unity 编译结果 |
| 资产使用和 Code Vision | 文档 | 同一组件挂在 Scene、Prefab 和嵌套实例，覆盖字段并绑定 UnityEvent。显示来源、实例值与调用位置，区分普通 C# 引用和隐式引用 |
| 序列化安全 | 文档、扩展 | 字段改名保留原值，检查 FormerlySerializedAs、重载回调、Prefab Override、丢失脚本和 GUID。未知资产或绑定歧义时禁止自动批量改写 |
| ShaderLab 与 HLSL | 本机、文档 | Properties、Pass、CGPROGRAM、HLSLINCLUDE、Packages 路径和宏展开，补全与定义跳转回到真实源文件，错误范围准确 |
| Shader 变体 | 本机、文档 | 同一 include 被两个 Pass 引用。切换 Metal/Vulkan、Desktop/Mobile 和互斥关键字，检查活动分支、补全和诊断同时变化，切回后无旧结果 |
| Compute 与 GLSL | 文档、扩展 | 同文件两个 kernel 各有独立宏，检查 numthreads、资源类型及引用。单独测 .comp、.vert、.frag，GLSL 不预设本机 Rider 已完整覆盖 |
| UI Toolkit 与数据文件 | 本机、文档 | UXML、USS、YAML、asmdef、asmref、包清单分别验证语言识别、引用、路径提示和错误定位；避免用 JSON 高亮代替程序集语义 |
| Unity 联动 | 本机 | 启动、连接、断开重连、刷新资源、Play/Pause/Step，控制台折叠、过滤、按域重载分组、堆栈定位以及 Editor/Player 日志 |
| 调试 | 本机、文档 | Editor/Player 附加，断点、条件、求值、协程、异常、纹理查看、Unity Pausepoint。检查暂停游戏和暂停调试线程的区别，分离不关闭 Editor |
| 测试 | 本机 | 分别发现和执行 Edit Mode、Play Mode 与独立 NUnit 测试，比较失败定位、单测重跑、调试、取消和状态回收 |
| Profiler | 本机 | 将采样结果关联到源码，区分运行时数据与静态性能提示。断开后标记历史数据，避免展示过期值 |

资料见 [Rider Unity 功能](https://www.jetbrains.com/help/rider/Features_Unity.html)、[Shader 编辑与变体](https://www.jetbrains.com/help/rider/Enabling-shader-keywords.html)、[Unity 集成总览](https://www.jetbrains.com/help/rider/Unity.html)。在线文档可能随版本更新，出现差异时优先回到本机复现。

## 两个会改变设计的发现

### 工作区必须有明确来源

MMD4Unity 已安装 [com.skir-hz.ide.winc 0.1.0](https://github.com/skir-hz/unity-ide-winc/tree/ffc0e75b929e64895a10ce038330c50c4ea3e7dd)，仅作可移除的参考。它通过反射调用 Visual Studio Editor 包的非公开 SDK 风格生成器。本机 2.0.28 的 SdkStyleProjectGeneration.cs 有删除同名 .sln 的逻辑，所以桥接包在发现对应 .sln 时主动暂停生成。它的冲突保护和测试值得借鉴，反射依赖及两套生成器争用同一批文件不适合作为长期架构。

| 本机快照 | 项目数 | 观察 |
|---|---:|---|
| MMD4Unity.sln | 127 | 对应的 .csproj 均存在，Assembly-CSharp.csproj 含 Rider 生成标记 |
| MMD4Unity.slnx | 101 | 全部包含在上面的 127 项里 |
| 差集 | 26 | 含 URP、Core、Shader Graph 测试，也有 Mono-Cecil 等项目。不能直接判定遗漏的项目都应当加载 |

两份解决方案共用同名 .csproj。仅选择不同入口无法隔离工程生成器，差异本身也不能证明哪份过期。临时双入口实验中 csharp-ls 0.28.0 识别到两个文件并选择 probe.sln，此结果不保证其他工程的选择顺序。MMD4Unity 的 .winc/config.json 只有文件排除项，并未选择语言服务。移除桥接包不会自动证明已有文件已清理或引用已刷新。

**独立运行的验收**：在隔离样本中不装该包、不启动 Rider、无旧 .sln/.slnx 及 .csproj，验证 Winc2Unity 能通过自有 Editor 包获取程序集快照。快照按平台和程序集记录源、宏、引用、分析器、生成器与版本，使用公开的 Unity 编译接口，缺失信息单独标记。按后端需要生成隔离工程，保持源码 URI 指回真实文件。先验证 LSP 对根目录外源码、跨项目跳转和重载的支持。只读复用可信的现有工程作为兼容模式。避免向项目根写第二套同名文件，避免反射调用其他 IDE 的内部类。无快照且 Unity 未启动时，显示当前仅有语法支持的原因。

### Shader 的关键是当前编译上下文

Rider 本机资源提供图形 API、平台、关键字启用与抑制、逐上下文重置。历史日志还出现过 ShaderVariantHighlightStage 的 inactive node is already set 异常，未复现，不能由此判断当前版本稳定性。将快速切换分支、连续编辑和撤销列入回归。用同一份源文件在不同上下文产生不同的预期结果，验证旧请求不会覆盖当前结果。缓存至少区分入口、Pass、阶段、API、宏、include 依赖与文档版本，优先服务当前上下文，避免枚举全部组合。

## 依赖审查

以下均为候选，按检出的提交评估。查看了仓库历史和 CI 定义，未核实全部远程任务是否通过。提交量和标签数只用于判断维护跨度。未执行候选仓库的构建脚本。只有 csharp-ls 0.28.0 做了本机协议实验。

| 候选与证据 | 稳定性及设计判断 | 决策 |
|---|---|---|
| [csharp-ls](https://github.com/razzmatazz/csharp-language-server/blob/55523b9/CHANGELOG.md) | 多年维护，标准 LSP 边界清晰。0.29 起要求 .NET 11，本机只有 8 与 10。0.28 的单项目实验成功，缺 Mono MSBuild 时有回退警告。后续版本涉及还原、工作区诊断与加载优化，不能将改进算给 0.28 | 固定 0.28 做基线，评估大型工程、取消、重复加载与磁盘写入后再选默认版本 |
| [ownself/shaderlab-ls](https://github.com/ownself/shaderlab-ls/tree/dc7c622) | 32 次提交、5 个标签、单一作者。CI 定义覆盖 macOS 测试与 arm64 发布，二进制冒烟只检查版本。源码 SDK 要求高于本机。局部改名会重新解析与绑定，限制未知语法的修改范围，设计值得借鉴 | 最先验证混合语言和重命名边界。未证明大型 URP、取消与长驻稳定性 |
| [shader-sense](https://github.com/antaalt/shader-sense/blob/876c112/shader-language-server/src/server/shader_variant.rs) | 历史较长，Rust 分析库与服务分离。变体依赖自定义通知 textDocument/didChangeShaderVariant，服务保留最近一次选择。Winc 0.3.1030 未找到发送该通知的路径 | 优先验证独立 GLSL 与 HLSL。若要加适配层，先测两个标签页切换是否串用变体，不在同一文档并开两套诊断 |
| [UnityCSharpLSP](https://github.com/gadget114514/UnityCSharpLSP/tree/bf6fec9) | 检出历史集中于 2026-11-15 至 11-30，42 次提交、单一作者，未见 GitHub Actions 工作流。本机 Managed 路径与探测规则不吻合，独立重建 Unity 工程模型有漂移风险 | 参考 GUID 和隐式引用测试场景，暂不接入主链路 |
| [msagca/shaderlab-ls](https://github.com/msagca/shaderlab-ls/tree/d9f821f) 与 [shader-ls](https://github.com/shader-ls/shader-language-server/tree/508fff1) | 前者 CI 目标集中在 Windows/Linux，后者功能清单缺关键诊断与定义跳转 | macOS 首版暂缓 |
| [unity-ide-winc](https://github.com/skir-hz/unity-ide-winc/blob/ffc0e75b929e64895a10ce038330c50c4ea3e7dd/Editor/WincProjectSync.cs) | 能保护旧解决方案，有冲突测试，依赖私有生成器且冲突时无法继续同步 | 只作参考，移除后核心功能必须独立成立 |

### 接入门槛与下一轮实验

1. **先验正确性**。以 MMD4Unity 的资产、程序集和测试差集，以及 LaevatainRenderPipeline 的 13 个 ShaderLab 文件和 29 个 HLSL 文件为样本。只读原工程，写入实验在隔离样本完成。记录 Rider、Unity、候选后端三方结果与差异原因。
2. **再验稳定性**。重复切换工程、平台、分支和域重载，覆盖服务中断、取消和重启。若出现错误改写、跨项目结果泄漏、过期诊断长期覆盖或无法恢复的重载失败，先阻止默认启用。
3. **量化轻量性**。同机同工程分别测裸 Winc、单服务、双服务和 Rider。区分冷启动及热缓存，记录首个正确补全、热请求 P50/P95、空闲 CPU、整体进程树内存、文件写入和关闭后残留。Unity 共用进程单列。当前未做完整对比，不能宣称节省比例。
4. **审查可维护性**。锁定版本、验证来源和许可证，检查依赖体积、公开接口、错误归属、回滚方式、测试可复现性。优先选择可单独卸载、替换、离线运行的组件。若引入代理只为转发标准 LSP，直接移除代理。只有实验证明确需协议转换或隔离时才增加进程。
