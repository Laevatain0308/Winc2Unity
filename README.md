# Winc2Unity

本机已接入 Winc 0.3.1030 的 C# 语言服务。打开可信的 Unity 工程根目录，进入 `.cs` 文件即可使用。首次启用由 Winc 按工作区确认。MMD4Unity 已完成两阶段实测，详见 [第一阶段报告](Phase1.md) 与 [第二阶段报告](Phase2.md)。

| 本机 Winc 的 VS Code 键位 | 用途 |
|---|---|
| ⌘I、Tab | 请求、接受补全 |
| ⌘K 后 ⌘I | 显示文档 |
| F12、⇧F12 | 转到定义、查找引用 |
| ⌘⇧P → 重新启动语言服务器 | 手动重置语言服务状态 |

## 工作机制

[启动器](winc-unity-lsp) 调用 [workspace.py](workspace.py)，按 Winc 提供的工作目录识别 Unity 工程：
- **非 Unity C# 工程**直接 `exec` 运行原生 `csharp-ls` 默认发现。
- **Unity 工程**由 [proxy.py](proxy.py) 编排运行：优先读取同名 `.sln`（无则 `.slnx`），仅使用工程内 `.csproj` 并排除 `.Player.csproj`；在 `.local/solutions/` 生成隔离的影子 `.csproj` 与 `Active.slnx`，将非活跃项目的 `<ProjectReference>` 改写为复用 `Library/ScriptAssemblies/*.dll`（含完整传递依赖闭包与过期/脏文件自动回退保护），不改写 Unity 原文件。
- **按需加载与跨程序集正确性**：打开延迟项目源码、对包或延迟程序集符号执行 F12（通过 [metadata.py](metadata.py) 的纯 Python ECMA-335 类型索引反查所属 `.csproj`）或执行跨程序集引用查找 / 实现查找 / 重命名时，代理透明晋升所需程序集并重放未保存的 UTF-16 文档缓冲区；同时监听 `.csproj`/`.sln`/`.slnx` 与脚本增删实现自动同步。
- **Hover 与补全增强**：[hover.py](hover.py) 与 [completion.py](completion.py) 结合 ECMA-335 元数据、包源码 `///` 懒解析与锁定开源注解（[data/unity_annotations.json](data/unity_annotations.json)，来源与许可证见 [data/NOTICE.md](data/NOTICE.md)），为源码、未晋升包 DLL 与 Unity 核心 API 补全完整声明、枚举值、`[Pure]`/`[NotNull]`、Unity 生命周期片段、未导入类型自动 `using`、成员优先排序、`ScriptReference` 与源码链接；代理层采用非阻塞并发转发、0 ms `$/cancelRequest` 透传与 60 ms 主动推送诊断，降低编辑态延迟。

可通过环境变量 `WINC_UNITY_LSP_MODE` 切换加载策略：
- `auto`（默认）：包项目一律复用预编译 DLL 并按需晋升；小型用户工程直接加载全部 `Assets/` 项目，大型多 asmdef 工程自动按首个打开文件延迟加载非活跃用户项目。
- `lazy`：强制仅加载首个打开文件所属程序集，其余程序集全部延迟加载并按需晋升。
- `editable`：加载全部可编辑项目，延迟全部包项目。
- `full`：第一阶段全量 Editor 解决方案基线模式（不经代理）。

用户配置中的 `lsp.commands.csharp` 是全局项。只对可信项目启用，MSBuild 会读取项目提供的构建逻辑。无需安装第三方 Winc 桥接包。安装位置需要保持不变，移动仓库前请先撤销登记。

## 新环境安装

当前实现针对 macOS，依赖 `/usr/bin/python3`（3.9+）、.NET SDK 10 和 Winc 的标准 JSON 用户配置。当前机器已经完成安装，无需重复执行。

```sh
dotnet tool install csharp-ls --version 0.28.0 --tool-path "$PWD/.tools"
python3 configure.py
```

重开 Winc 使配置生效。若已有其他 C# 提供者，安装脚本会停止并保留原配置。移除本项目登记可运行以下命令并重启 Winc。

```sh
python3 configure.py --remove
```

## 复测

```sh
python3 -m unittest -v
python3 benchmark.py "$HOME/Documents/Unity/Project/MMD4Unity"
WINC_UNITY_LSP_MODE=lazy python3 benchmark.py "$HOME/Documents/Unity/Project/MMD4Unity"
python3 verify_phase2.py "$HOME/Documents/Unity/Project/MMD4Unity"
python3 sample.py 60 > .local/usage-new.csv
```

协议测试固定针对本次 MMD4Unity 的样本和引用数，脚本变化后需要复核断言。所有测试均另起语言服务，编辑仅在内存中发生，不写入 Unity 工程文件。
