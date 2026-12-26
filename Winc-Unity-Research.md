# Winc 接入 Unity 的可行性与开发顺序

调研基线为 macOS arm64、Winc 0.3.1030、Unity 6000.6.9f1。Winc 发布标签对应 4e1a8ee，另检查了上游 aa7add9、官方插件 dd4964c 和注册表 9403bb9。下文把已验证行为、上游声明和建议分开记录。

## 结论

后续选型以 [本机 Rider 2026.2.1 验收矩阵与依赖审查](Rider-Baseline.md) 为准。MMD4Unity 已有的第三方 Winc 桥接包只作参考，允许移除，不作为安装或运行依赖。

先用原版 Winc 跑通一个真实 Unity 解决方案。首版只交付声明式插件、外部语言服务接入和工程健康检查。首轮只读已有工程，独立运行阶段由自有 Unity Editor 包提供工程信息。日常脚本与 Shader 编辑可以分开交付。完整 Rider 工作流还涉及资产语义、调试、测试与运行时联动，不能用一次补全演示作为等价证明。

## 宿主和生态

- 本机全局 LSP、插件系统和 winc.dotnet 1.3.1 已启用。该插件有运行、构建、问题匹配等命令，未声明 languageServers。全局配置未指定 C# 服务，当前终端 PATH 未找到 csharp-ls 或 omnisharp。检查的注册表有 66 份插件登记，未找到专用 Unity、ShaderLab 或 C# 语言服务器插件。手动 Git、ZIP、目录分发仍可行。[官方清单](https://github.com/DEEIX-AI/winc-plugins/blob/dd4964c/plugins/dotnet/plugin.json) · [注册表](https://github.com/DEEIX-AI/winc-registry/tree/9403bb9/plugins) · [安装方式](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/README.zh-CN.md)
- Winc 的声明式插件可贡献语言、词法规则、片段、进程命令、语言服务器和调试器。没有发现通用的进程内扩展回调或任意自定义面板入口。先把语义放在独立进程中，避免把 VS Code 扩展宿主引入 Winc。[插件字段](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-config/src/plugin/keys.rs) · [协议能力](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-lsp/src/client/writer.rs)
- 内置 csharp、hlsl、glsl。GLSL 的 .comp 和 Unity 的 .compute 要分开。没有找到 .shader、.cginc、.compute 的内置专用映射。图标与文件关联不能证明语义可用。[语言表](https://github.com/DEEIX-AI/Winc/tree/v0.3.1030/crates/winc-syntax/src/lang/generated)
- C# 没有专属工作区根标记。打开文件夹时优先使用包含文件的工作区，否则可能落到仓库根或脚本目录。多项目仓库必须验证 initialize.rootUri。Winc 的 ServerKey 包含根、程序、参数和配置，没有单独的语言 ID。让 ShaderLab 与 HLSL 使用相同启动配置有机会共用进程，需实际核对进程数。[根目录选择](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-lsp/src/server.rs#L225-L332) · [服务标识](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-app/src/app/lsp.rs)

## C# 对照实验

在临时目录安装 csharp-ls 0.28.0，使用本机 .NET 10.0.300。默认版本安装报 DotnetToolSettings.xml 缺失，固定版本成功。提取本机 Rider 集成生成的 Assembly-CSharp.csproj 属性，保留 C# 9、旧式 MSBuild、NoStdLib 和六个引用，移除其他工程、分析器与生成器。创建单项目 .sln，使用独立 JSON-RPC 客户端复用该版 Winc 的初始化能力声明，依次发 didOpen、hover、completion 和 diagnostic。

```csharp
using UnityEngine;
class Probe : MonoBehaviour {
 void Update() {
  transform.position = Vector3.zero;
  transform.MissingWinc();
 }
}
```

| 观察 | 含 UnityEngine.CoreModule | 仅去掉 CoreModule 引用 |
|---|---|---|
| position 悬停 | Vector3 Transform.position 与世界空间说明 | 空 |
| transform. 后的补全 | 返回 85 项，含 position、rotation、Translate | 0 项 |
| 诊断 | 不存在的成员报 CS1061 | 基类处已出现错误 |

含引用的一次运行，从启动到首个悬停 1.82 秒，全部请求到 2.03 秒。子进程资源统计 ru_maxrss 约 233 MiB，不能当作进程树总内存或稳定占用。服务提示缺少 Mono MSBuild，回退 .NET SDK。未在 Winc 窗口实测，也未加载完整解决方案。文档来自本机程序集旁的 XML，其他 Unity 版本需核实是否存在。

## 最短接入路径

1. 用现有 Unity IDE 集成生成项目文件。在 Winc 打开同时含 Assets、Packages、ProjectSettings 和解决方案的目录。先在可信项目内测试，检查 .csproj 的 Compile、HintPath、DefineConstants、ProjectReference、Analyzer 与 XML 文档。不要将 dotnet run 当作 Unity 的运行入口。
2. 将以下示例合并到 **Winc 用户配置**，程序名须在 GUI 可解析的 PATH 中，也可改用已安装工具的绝对路径。项目级 .winc/config.json 的 lsp.select 用于选择已定义的服务。多个解决方案并存时使用 csharp-ls --solution 明确目标，避免将特定工程名写入全局配置。[配置解析测试](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-config/src/config/tests.rs) · [服务排障](https://github.com/razzmatazz/csharp-language-server/blob/main/docs/troubleshooting.md)

```json
{
  "lsp": {
    "enabled": true,
    "commands": { "csharp": { "command": "csharp-ls" } }
  }
}
```

3. 在原版 Winc 验证上述三项，追加跨 asmdef 定义跳转、自动 using、带中文和 emoji 的诊断定位、Editor 与 Runtime 隔离、脚本新增及平台切换。若只在重启后恢复，先检查工程生成时间戳、服务的文件监听注册与重载。验证成功后，把命令迁入插件的 contributes.languageServers 并声明 process 权限，避免重复启动。配置示例未写入用户环境。
4. 若要从 Unity 双击定位，用 Editor-only 包实现 [IExternalCodeEditor](https://docs.unity3d.com/cn/current/ScriptReference/Unity.CodeEditor.IExternalCodeEditor.SyncAll.html)，由 OpenProject 调用 [Winc CLI](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-app/src/cli.rs) 的文件路径加行列参数。测试冷启动和已开窗口。切换默认编辑器前先解决 SyncAll / SyncIfNeeded 的生成责任，不能假定 Rider 继续刷新项目。独立模式用 CompilationPipeline.GetAssemblies 导出源文件、引用、宏和平台差异，交给能读取该模型的服务或生成隔离的工程文件。不要覆盖其他 IDE 的文件。

### 备选 C# 服务

[UnityCSharpLSP](https://github.com/gadget114514/UnityCSharpLSP/tree/bf6fec9) 声称能绕过 .sln，并支持序列化字段与资产引用。其[定位代码](https://github.com/gadget114514/UnityCSharpLSP/blob/bf6fec9/src/UnityCSharpLSP.Workspace/Locators/UnityInstallationLocator.cs) 检查 Data/Managed 或 Managed，本机对应目录为 Unity.app/Contents/Resources/Scripting/Managed。先做路径兼容与程序集清单比对，再决定是否替换 csharp-ls。自定义 unitylsp/* 请求需要额外客户端支持。若已有项目文件可靠，继续用标准 LSP 的维护成本较低。

## Shader 路线

| 文件 | 首选处理 | 必测行为 |
|---|---|---|
| .hlsl、.hlsli、.cginc | 内置 HLSL，加扩展名映射和 Unity 感知的服务 | Packages 路径、包缓存、本地包、宏与跨文件跳转 |
| .compute | 先关联 HLSL，再识别不同 kernel | #pragma kernel、numthreads、内核特有宏 |
| .shader | 独立 shaderlab 语言及词法规则，整文件交给混合语言服务器 | Properties、Pass、HLSLINCLUDE、CGPROGRAM、共享代码与错误行列 |
| .glsl、.vert、.frag、.comp | 内置 GLSL，单独评估 [shader-sense](https://github.com/antaalt/shader-sense) 配套服务 | 阶段识别、include 与版本指令 |

本机渲染管线工程 Assets 有 13 个 .shader 和 29 个 .hlsl，.shader 中有 39 处 HLSLPROGRAM、8 处 HLSLINCLUDE、4 处 CGPROGRAM。先验证同一个公共函数能否从不同 Pass 跳回原始定义。用两个 Pass 的不同宏制造一处只在其中一个 Pass 成立的错误，检查是否串报。再用独立 Compute 样本补足覆盖。

优先试 [ownself/shaderlab-ls](https://github.com/ownself/shaderlab-ls)，其文档覆盖上述 Unity 文件与包解析，其 CI 还定义了 macOS 测试和 arm64 发布，发布冒烟仅核对版本，固定 SDK 10.0.405 与本机 10.0.300 不一致。[msagca/shaderlab-ls](https://github.com/msagca/shaderlab-ls/blob/HEAD/docs/install/README.md) 的安装文档列出 Windows 和 Linux。[shader-ls](https://github.com/shader-ls/shader-language-server) 仍把诊断与跳转列为计划项。以上均未在本机执行。若现成服务无法正确处理嵌入块，再按 Pass 合成虚拟 HLSL，维护源位置映射。只有在能匹配当前变体时才显示编译错误，最终以 Unity 导入结果为准。

## 轻量化与 Rider 差距

本机样本根目录有 147 个 .csproj，不能据此推断全部同时加载。先量化全量方案，再对比当前程序集及其传递依赖。裁剪会漏掉反向引用，查找全部引用和重命名必须补齐，或明确提示范围。建议用同一工程、相同打开文件和缓存状态，对照 Winc 裸启动、只开 C#、再开 Shader 和 Rider。分别记录首个正确结果、热补全 P95、空闲 CPU、进程树内存与关闭后残留。只打开文本时不启动任何语义服务。若单项目约 233 MiB 的量级已经超预算，提供仅高亮和片段模式。

- 第一阶段验证上述 C# 与 Shader 用例。工程健康检查要能区分服务未启动、解决方案选错、引用失效和文档缺失。
- 第二阶段补 Unity 消息签名、SerializeField 误报处理、编译错误回传。用片段做入口，用 Roslyn 分析器识别错误签名。对照 Unity Console 核查误报。
- 第三阶段按需建立 .meta GUID 到场景、Prefab、UnityEvent 的只读索引。区分脚本挂载与方法调用。二进制资产、嵌套 Prefab 和重名方法需要 Unity Editor 确认。未验证序列化兼容前不自动改写资产。
- [Rider 的调试、测试与性能分析](https://www.jetbrains.com/help/rider/Unity.html) 各自独立验收。Winc 已有 [DAP attach 路径](https://github.com/DEEIX-AI/Winc/blob/v0.3.1030/crates/winc-app/src/app/debug/session.rs)，仍需兼容 Unity 运行时的调试适配器，用断点、变量、域重载和安全分离做验收。测试先用命令调用 Unity Test Framework 并回传结果。只在标准协议和声明式入口确实无法显示所需信息时，才向 Winc 上游提出最小接口改动。
