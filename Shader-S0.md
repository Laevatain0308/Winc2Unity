# S0 · Unity Shader 变体、语义与诊断

**选型建议**　用 Rust 编写独立的 `winc-unity-shader-lsp`，通过一个 Winc 服务入口协调两条分析路径。先用 ownself 做交互式 HLSL 分析，用 shader-sense 的 Rust 验证接口显式加载工程对应的 Unity DXC，异步检查当前入口。两个现成 LSP 均不满足整套目标。此次只提交实验代码与数据，尚未接入生产插件。

## 测试范围

macOS arm64，Rider 2026.2.1 RD-262.9437.287，Unity 6000.6.9f1，Winc 0.3.1030 custom。MMD4Unity `d9a8b8b`，LaevatainRenderPipeline `8c7222e`。候选均为本机 Release 构建。

- [ownself/shaderlab-ls dc7c622](https://github.com/ownself/shaderlab-ls/tree/dc7c62297cf7df8fef6d521316fe6b7389ebc1f4) 使用本机 .NET 10.0.300，从检出目录外构建 net10.0 项目，未改源码。上游 global.json 指定 10.0.405，本轮没有声称通过上游全套测试。
- [shader-sense 876c112](https://github.com/antaalt/shader-sense/tree/876c112c6422858272fa50b0858eb51919a276c4) 使用 Rust 1.99.1、锁文件与 shader-language-server 2.1.1。另在独立副本把 [server.rs](https://github.com/antaalt/shader-sense/blob/876c112/shader-language-server/src/server.rs#L512) 的接收超时从 200 ms 改为 2 ms，标记为 sense-fast。原版和修改版分开计分。
- Rider 部分来自实际 UI，后端部分通过 stdio 回放。文件变体只通过 didOpen 发送。Winc 的候选排序、菜单绘制、跨窗口刷新和 Unity 导入未计入。只验证 D3D11、Desktop、Vertex 的选定样本，未验证 Metal、Vulkan、Fragment、Compute 或变体全集。

## Rider 实测

| 工程与位置 | 操作和观察 |
|---|---|
| MMD4Unity · MmdCommon.hlsl | 上下文列表有 20 个手动选项。指定 MmdClassic 的 DepthOnly:331 后，开关 _ALPHATEST_ON，计数 0/1 → 1/1 → 0/1。第 356 行由非活动提示和灰色变为彩色，关键字加粗并带下划线。开时 F12 从 356:37 跳到 328:12，关时同位置提示找不到声明。关闭时文件有 1 个黄色警告，开启时黄色警告消失（在下方隔离工程中确认为冗余初始化警告 `局部变量 'output'必须先在所有路径中重新赋值，然后才被读取`）。结束后恢复本轮起始 ForwardLit:69、0/17、108:9。 |
| LaevatainRenderPipeline · Common/DepthOnlyPass.hlsl | 自动和手动 Lit.shader:DepthOnly:184 都显示 0/0。第 45 行 output.uv 执行 F12 出现多个同名候选，含 DummyPipelineShader 等文件。第 47 行 output.positionCS 准确跳到 32:12。 |
| 对照源码 | Lit.shader:190 附近通过 include_with_pragmas 引入 CommonDepthOnlyKeywords.hlsl，其中显式声明 Alpha、Parallax、Smoothness、LOD 等关键字。Rider 在这一位置没有暴露这些选择。该现象不能推断为所有 include_with_pragmas 均不受支持。 |
| 隔离工程 ShaderS0 · S0Variant.shader（内联） | 获授权信任并将 `.csproj` 设为标准 Unity 生成格式（`v4.7.1` + `UnityEngine.dll`/`UnityEditor.dll`）后，Rider 启用 `UnityShaderModule`，显示 `变体: 0 / 2`（`_ALPHATEST_ON`、`_PARALLAXMAP`）。5 态（关 → A → A+P → P → 关）下，独立补全浮窗候选与 Tab 真实落字 5/5 命中：`OFF`/`P` 仅 `positionCS`（`u`/`viewD` 无浮窗不落字），`A` 出现 `positionCS`/`uv`，`A+P` 出现 `positionCS`/`uv`/`viewDirTS`。诊断仅在 `A` 与 `A+P` 报出 `无法解析符号's0Missing'`（1 错误），并附带未使用字段/局部变量警告；关 `A` 时错误清零，转为冗余初始化警告。 |
| 隔离工程 ShaderS0 · S0Test.hlsl（共享头文件） | 打开 `S0Include.shader` 后，上下文列表出现 `S0Include.shader:DepthOnly`，自动上下文下显示 `变体: 0 / 2`。5 态补全浮窗、Tab 落字与 `s0Missing` 错误开关与内联样本完全一致；作为头文件不报未使用结构体字段警告。 |
| 隔离工程 ShaderS0 · MmdCommon.hlsl 副本 | 打开 `MmdClassic.shader` 后上下文出现全部 5 个 Pass；在自动上下文（`DepthNormals`，`0/2 → 1/2 → 0/2`）下实测 `MmdDepthVertex` 的 `input.`：3 态补全浮窗与 Tab 落字 3/3 命中（`OFF` 仅 `positionOS`，`A` 出现 `positionOS`/`uv`，回切收回），并确认随 `_ALPHATEST_ON` 出现/消失的黄色警告为 `局部变量 'output'必须先在所有路径中重新赋值，然后才被读取`（另含 9 条拼写提示）。 |

补全浮窗在 macOS 辅助功能树中以独立无标题窗口（`AXUnknown`）呈现，而非嵌套在主窗口内；同时本机 Rider 键位将「基本补全」绑定为 `Cmd+I`、`Tab` 默认绑定「插入内联提案」，因此隔离实测通过菜单触发基本补全，仅在浮窗出现时按 `Tab` 落字，以排除本地 Full-Line 内联补全干扰。原工程未通过 Tab 改写源码；隔离实测结束后三个样本文件均已复原，完整记录见 [rider_s0.json](results/shader-s0/rider_s0.json)。第二工程首次打开时文件搜索框失焦，搜索词误入 SSGIRenderFeature.cs，随即撤销并核对 git 工作区干净。

## 变体与预期

A 代表 `_ALPHATEST_ON`，P 代表 `_PARALLAXMAP`。MMD 查询 MmdDepthVertex 中的 input，LRP 查询 DepthOnlyVertex 中的 output。对照的是同一文档版本内连续切换，包含回切。每个项目和模式使用独立进程。

| 工程 | 切换顺序 | 固定字段 | uv 出现 | viewDirTS 出现 |
|---|---|---|---|---|
| MMD | 关 → A → 关 | positionOS | 第 2 步 | 无 |
| LRP | 关 → A → A+P → P → 关 | positionCS | 第 2、3 步 | 第 3 步 |

**输入分层**　slice 从实际结构体和相关条件提取最小样本，去掉实例化宏，保留一处无条件 uv 访问。fault 用条件保护访问，并在启用时访问不存在的成员。full 直接发送磁盘全文。d3d 增加 API、平台、阶段、目标。pass 在此基础上为 LRP 补入上游 LitInput.hlsl，MMD 已包含 MmdInput.hlsl。broken 在完整样本的 Alpha 分支插入一条访问 output.s0Missing 的语句。此处对 include 环境做了受控重建，未模拟 Unity 全部编译注入。LRP 虚拟文档比原文多一行。

ownself 使用 shaderlab.setAnalysisVariant，显式置真和置假相关宏。shader-sense 使用 textDocument/didChangeShaderVariant 并传 URI、阶段、入口、宏、搜索根。两者收到相同关键字状态，测试没有让后端猜测当前 Pass。Unity DXC 仅由 shader-sense 路径使用。

## 主结果

每行 8 个状态。补全要求切换后首次与等待 450 ms 后末次查询都精确匹配去重后的成员集合。F12 要求开启时命中当前文件的目标行，关闭时返回空。Hover 只检查 float2 类型或空。错误按 severity=Error 统计，正常时零错误，故障时必须恰有一条包含目标字段名且落在正确行的错误。5 个关闭状态通过零错误检查，单独列出 3 个真正的故障命中。

| 原版后端 | 成员集合 | F12 | Hover | 正常状态无错误 | 故障状态综合 | 启用时确实检出故障 |
|---|---:|---:|---:|---:|---:|---:|
| ownself | 8/8 | 8/8 | 8/8 | 8/8 | 5/8 | 0/3 |
| shader-sense + Unity DXC | 0/8 | 4/8 | 4/8 | 8/8 | 8/8 | 3/3 |

- ownself 在上述完整样本的活动引用处给出了正确类型，但 Hover 仍提示未选择变体。激活时 uv 引用标成 property，声明仍是 comment。缩小到 slice 时，关闭状态下无条件访问仍可跳到非活动字段。S1 需要独立校验目标范围、过滤非活动符号并修正声明着色。
- shader-sense 的 MMD 成员列表始终为空，LRP 始终返回 6 项，含 DepthOnlyVertex、UNITY_VERTEX_OUTPUT_STEREO、z。最小样本也始终暴露受条件控制的成员，编译器却会按宏准确报错。修改等待时间未解决语义差异。
- [ShaderLab 原文件探针](results/shader-s0/shaderlab.jsonl) 中 ownself 对普通 include 和 include_with_pragmas 路径 3/3 命中，pragma vertex 中的 MmdClassicVertex、MmdDepthVertex、DepthOnlyVertex 都未返回定义。shader-sense 只测试 HLSL 输入。
- [双文档回放](results/shader-s0/isolation.jsonl) 用两个无相互引用的同构缓冲区。ownself 的命令不带 URI，开 A 后两个文件都显示 uv，切换另一个文件会一起变化。shader-sense 在第一个文件开启时只给它报错，切到第二个并关闭后，第一个文件也失去此前错误。两者都需要外部保存每个文档的上下文。此处未模拟请求乱序。

## 诊断路径与 Rust

默认 shader-sense 未找到 libdxcompiler.dylib，回退到 glslang。未设图形 API 时出现 unsupported shader api，补齐 D3D11 后遇到 WaveReadLaneFirst 重定义。只加载 Unity DXC 仍有包路径错误。使用项目 PackageCache 的本地 Packages 软链接镜像后，MMD 报 HLSL 三元表达式问题，LRP 在 A 下缺 _BaseMap_ST 等声明。改用 HLSL 2018 并补齐 LitInput 后，两项目的正常状态全部清零。HLSL 2018 是这个样本的验证配置，不能作为所有 Unity 版本的默认值。

| 正常 pass 模式 | 热补全中位数 | 切换发出到首次补全中位数 |
|---|---:|---:|
| ownself | 2.42 ms | 142.54 ms |
| shader-sense 原版 + DXC | 205.09 ms | 306.42 ms |
| shader-sense 2 ms 副本 + DXC | 3.63 ms | 105.06 ms |

每行 40 个串行热请求、8 个切换请求，含第一次设置。两工程混合分布，不能当作用户按键延迟。ownself 的 MMD 三次切换为 424、343、330 ms，LRP 为 177、108、62、71、64 ms。队列等待对响应时间影响很大，降低等待也可能增加连续编辑时的重复分析。原版 shader-sense 主实验 4 个会话均返回 shutdown 应答，但发 exit 并关闭输入后 3 秒内没有退出，由脚本回收。原因尚未定位。

[独立 Rust 探针](experiments/s0_dxc.rs) 直接调用 shader-sense 的 Dxc::new 和 validate_shader。复用编译器、每次按需读 include，不经过 LSP、符号解析和 UI。5 轮 × 8 状态 × 正常与故障两组，[80 次](results/shader-s0/rust.csv)均满足错误数量和成员名断言。MMD 正常中位数 30.304 ms，故障 28.712 ms，LRP 正常 12.249 ms，故障 11.760 ms。结果支持把编译诊断放到独立工作线程，不能据此声称 Rust 比 Python 或 C# 快多少。

## 自研边界

1. Rust 负责协议、文档快照、Unity 项目与包解析、Pass 和 include 反向索引、pragma 入口链接、关键字组、宏与当前分支、位置映射及取消。缓存键包含入口、include 位置、阶段、API、有效宏、依赖版本。每次切换递增上下文序号，发布前同时检查文档版本和序号。
2. 用单个 ownself 工作进程做限范围试接。先验证能否按文档生成保持行列的活动源码并过滤错误目标，避免全局命令影响其他标签页。若必须频繁切换全局状态且仍需数百毫秒，优先改为按文档传入上下文或复用其分析库。不要为每个变体常驻一个进程。
3. 以 Rust 直接调用 shader-sense 验证接口，使用本机匹配的 Unity DXC。优先校验当前入口，合并过期任务，在保存或输入停顿后发诊断。未解析上游时标记环境不足。Unity 实际导入仍是编译争议的裁决依据。
4. 保留两份 .syntax 即时高亮，以语义覆盖字段、入口、宏和内置函数。通过 Winc 的 inactiveRegions 表达分支，避免直接把所有 comment token 当作非活动代码。S1 的首个验收点是双标签页反向切换时补全、导航、声明和诊断同步且无串用。
5. 保留现有 C# 代理和 Roslyn。若要迁移，先测 Python 元数据索引、JSON 编解码与后端耗时占比，再决定是否仅迁移热点。本轮没有运行完整 Winc2Unity 的 Rust 等价改写。

## 复测

在仓库根执行，候选源码与构建放入已忽略的 .local/s0。设置 UNITY_PROJECTS 可替换工程父目录。首次在空实验目录使用以下命令。

```sh
mkdir -p .local/s0
git clone https://github.com/ownself/shaderlab-ls.git .local/s0/own
git -C .local/s0/own checkout dc7c622
git clone https://github.com/antaalt/shader-sense.git .local/s0/sense
git -C .local/s0/sense checkout 876c112
dotnet build .local/s0/own/src/ShaderLab.LanguageServer -c Release
cargo build --locked --release --manifest-path .local/s0/sense/Cargo.toml -p shader_language_server --bin shader-language-server
python3 experiments/s0_shaderlab.py
python3 experiments/shader_s0.py own pass broken
export S0_DXC=/Applications/Unity/6000.6.9f1/Unity.app/Contents/Frameworks
S0_MIRROR=1 S0_2018=1 python3 experiments/shader_s0.py sense pass broken
python3 experiments/s0_isolation.py own
python3 experiments/s0_isolation.py sense
mkdir -p .local/s0/sense/shader-language-server/src/bin
cp experiments/s0_dxc.rs .local/s0/sense/shader-language-server/src/bin/
cargo build --locked --release --manifest-path .local/s0/sense/Cargo.toml -p shader_language_server --bin s0_dxc
.local/s0/sense/target/release/s0_dxc "${UNITY_PROJECTS:-$HOME/Documents/Unity/Project}" "$PWD/.local/s0/mirror" "$S0_DXC"
python3 experiments/s0_summary.py
```

最后一条读取[已保存记录](results/shader-s0/)，其余命令向标准输出报告新数据。own-pass 与 own-broken 是 ownself 主实验，stock 是 shader-sense 原版带 DXC 的两组，sense-fast-pass 是等待 2 ms 的副本。baseline 为最小样本和原文件，d3d 为目标宏对照，dxc 和 mirror 为包路径实验。记录保留前 25 个去重候选、截断的 Hover 与定义摘要、部分诊断及请求时间，非完整协议日志。
