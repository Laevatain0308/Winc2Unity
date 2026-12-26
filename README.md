# Winc2Unity · 第一阶段

本机已接入 Winc 0.3.1030 的 C# 语言服务。打开可信的 Unity 工程根目录，进入 .cs 文件即可使用。首次启用由 Winc 按工作区确认。MMD4Unity 已确认。详见[实测报告](Phase1.md)。

| 本机 Winc 的 VS Code 键位 | 用途 |
|---|---|
| ⌘I、Tab | 请求、接受补全 |
| ⌘K 后 ⌘I | 显示文档 |
| F12、⇧F12 | 转到定义、查找引用 |
| ⌘⇧P → 重新启动语言服务器 | 刷新项目清单或恢复异常诊断 |

[启动器](winc-unity-lsp) 调用 [workspace.py](workspace.py)，按 Winc 提供的工作目录识别 Unity 工程。优先读取同名 .sln，无此文件时读取 .slnx。仅使用位于工程内的 .csproj，排除 .Player.csproj。将路径写到本仓库 .local/solutions/ 下的独立 Editor.slnx，再以 exec 运行 csharp-ls。不会改写 Unity 生成的工程或解决方案文件。目录名必须与解决方案名一致。清单变化后需重启语言服务器，暂未实现自动生成项目、Player 模式与 Unity 专用检查。

用户配置中的 lsp.commands.csharp 是全局项。普通 C# 工程走 csharp-ls 默认发现。只对可信项目启用，MSBuild 会读取项目提供的构建逻辑。无需安装第三方 Winc 桥接包。安装位置需要保持不变，移动仓库前请先撤销登记。

## 新环境安装

当前实现针对 macOS，依赖 /usr/bin/python3（3.9+）、.NET SDK 10 和 Winc 的标准 JSON 用户配置。当前机器已经完成安装，无需重复执行。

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
python3 sample.py 60 > .local/usage-new.csv
```

协议测试固定针对本次 MMD4Unity 的样本和引用数，脚本变化后需要复核断言。该测试另起一个语言服务，在内存中制造并修复错误，不写入脚本。采样器默认每秒读取一次本机编辑器进程树，CPU 值按单核 100% 计。
