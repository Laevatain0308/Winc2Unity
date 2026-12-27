# Winc2Unity

本机已接入 Winc 0.3.1030 的 C# 语言服务。打开可信的 Unity 工程根目录，进入 `.cs` 文件即可使用。首次启用由 Winc 按工作区确认。MMD4Unity 已完成两阶段实测，详见 [第一阶段报告](Phase1.md) 与 [第二阶段报告](Phase2.md)。

ShaderLab 与 Unity HLSL 通过 [Shader LSP](shader-lsp/) 提供参数提示、补全、跳转和变体切换。候选语言服务器的实测结果与 Rust 选型见 [Shader S0](Shader-S0.md)。

| 本机 Winc 的 VS Code 键位 | 用途 |
|---|---|
| ⌘I、Tab | 请求、接受补全 |
| ⌘K 后 ⌘I | 显示文档 |
| ⌘⇧Space | 在支持参数提示命令的 Winc 中显示或翻页查看重载 |
| F12、⇧F12 | 转到定义、查找引用 |
| ⌘⇧P → 重新启动语言服务器 | 手动重置语言服务状态 |

## 工作机制

[启动器](winc-unity-csharp-lsp) 调用 [workspace.py](workspace.py)，按 Winc 提供的工作目录识别 Unity 工程：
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
git clone https://github.com/ownself/shaderlab-ls.git .local/s0/own
bash build_shader_backend.sh
cargo build --release --locked --manifest-path shader-lsp/Cargo.toml
ln -s "$PWD/winc-unity-shader-lsp" /opt/homebrew/bin/winc-unity-shader-lsp
ln -s "$PWD/winc-unity-csharp-lsp" /opt/homebrew/bin/winc-unity-csharp-lsp
```

已有 shaderlab-ls 仓库时可跳过克隆，运行 `bash build_shader_backend.sh /path/to/shaderlab-ls`。脚本从固定提交 `dc7c622` 导出临时副本，在着色时复用解析和绑定结果，隔离悬停或跳转附加的依赖信息，构建到 `.tools/ownself/`。着色与字段悬停的后端改动保存在 `shader-lsp/shaderlab-ls.patch`。环境变量 `WINC_SHADER_OWNSELF` 优先于该目录，使用外部版本时请用 `python3 -B verify_shader_s1.py` 检查语义回归。

Shader 代理只发布 Unity DXC 诊断，初始化时关闭语义后端的重复诊断。DXC 诊断依赖本机 Unity 安装。

DXC 成功验证当前 HLSL 后，代理通过内部 Hover 请求的可选字段 `activeMacroNames` 传递可能冲突的宏名。补丁只对绑定唯一、条件路径一致且无相关宏冲突的同文件结构体参数数值字段复用单文件结果。文档、依赖或变体重新调度后旧结果即失效。未完成验证、宏冲突、跨文件、缺少 DXC 等情况保留完整分析，首次查询可能较慢。Winc 无需识别该字段。

以上示例假设 /opt/homebrew/bin 在 Winc 的 PATH 中。将仓库绝对路径加入 Winc 的 `plugins.dev` 后重开 Winc，按提示确认工作区的进程权限。已有用户级 C# 命令时，该命令优先。

仅在沿用旧版直接登记方式时使用 `python3 configure.py`，它会迁移本仓库原启动器的绝对路径并保留其他提供者。移除旧版直接登记可运行以下命令并重启 Winc。

```sh
python3 configure.py --remove
```

## 复测

```sh
python3 -m unittest -v
cargo test --manifest-path shader-lsp/Cargo.toml
python3 verify_shader_s1.py
python3 benchmark_shader_signatures.py
python3 benchmark.py "$HOME/Documents/Unity/Project/MMD4Unity"
WINC_UNITY_LSP_MODE=lazy python3 benchmark.py "$HOME/Documents/Unity/Project/MMD4Unity"
python3 verify_phase2.py "$HOME/Documents/Unity/Project/MMD4Unity"
python3 sample.py 60 > .local/usage-new.csv
```

协议测试固定针对本次 MMD4Unity 的样本和引用数，脚本变化后需要复核断言。所有测试均另起语言服务，编辑仅在内存中发生，不写入 Unity 工程文件。
