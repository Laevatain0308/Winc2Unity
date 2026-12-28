# ShaderLab S3 分阶段接入

Winc 只负责在服务请求跟踪时通知当前文档版本和光标行。支持 experimental.contextLine 的客户端在 .shader 内自动选取 Program，旧客户端仍可手选。共享头文件保留调用方菜单。变体保留用户请求，同组冲突按声明顺序选择首个请求项。

Rust 负责工程、反向索引、变体和投影。ownself 在独立原文缓冲区上按宿主、Program 起始行和变体构造 Guarded 模型，处理入口和普通定义跳转、成员补全及成员悬停。每个 worker 最多缓存两份模型，检查文件依赖，空点号补全使用临时副本。未支持的查询回到原路径。入口的文本回退限制在当前 Program、可见共享块及其包含文件。诊断仍使用 DXC，签名和高亮未迁移。当前按桌面 D3D11 分析，普通查询默认主入口阶段，未实现任意位置的多阶段推断。

## 验证

在插件目录执行以下命令。基准依赖 [S2](Shader-S2.md) 所述的本地项目。s1 是实验脚本对当前部署版本的固定称呼。

```sh
bash build_shader_backend.sh
cargo build --locked --release --manifest-path shader-lsp/Cargo.toml
cargo test --locked --manifest-path shader-lsp/Cargo.toml
python3 -B verify_shader_s3.py
python3 -B verify_shader_s1.py
python3 -B experiments/s2/run.py --engines s1 --rss --out results/shader-s3
```

[原始结果](results/shader-s3) 记录入口 2/2、变体字段集合 8/8、活动及关闭分支目标 21/21。两项目各组 30 次，切换额外校验 uv 共 60/60。下表每格从 S2 仅修复写帧的 S1-F 到 S3，延迟单位 ms，RSS 为采样最大值 MiB。首次入口是单次启动观测，其余耗时取中位数。采样后仅收紧了入口文本回退的搜索范围，重新运行了两套集成测试。

| 项目 | 启动至入口 | 热 F12 | 两个已缓存变体切换后 F12 | 编辑后 F12 | RSS |
|---|---:|---:|---:|---:|---:|
| MMD | 99 → 445 | 2.79 → 1.18 | 184.06 → 2.31 | 181.29 → 160.42 | 301.0 → 285.8 |
| LRP | 119 → 279 | 1.59 → 0.75 | 70.88 → 1.41 | 58.01 → 73.70 | 200.6 → 219.3 |

切换用例恰好容纳在两项缓存中。首次解析需要建立语义模型，编辑可能使模型失效。此处未等待 DXC 完成，也没有测量长期内存峰值。继续迁移前应验证第三个变体轮转、冷启动和依赖编辑的重建成本。
