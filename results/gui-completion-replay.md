# MMD4Unity 补全弹窗复测

在本机 Winc 命令面板执行“重新启动语言服务器”，状态由 winc-unity-lsp 正在启动恢复为就绪后开始。Rider 使用本机已打开、已连接 Unity 的会话。两边均在 Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs 的 AddRenderPasses 内、opaquePass.Setup 上方临时插入第 42 行，起始列 13。复现录屏 2026-12-26 20.20.33.mov 的输入顺序，逐步观察与连续输入分开测试。没有逐帧同步原停顿，也没有手动唤出补全。

## Winc 首次看到弹窗

从发出最后一个字符到取得截图，含自动化和截图开销。首张已有候选时只给上界。录屏用约 0.2 秒间隔取样，两处点号到列表出现约 1.4 秒和 2 秒。首次物理句点键产生中文句号，无补全，排除该次并改用 ASCII 点号重放。

|输入|首张可见样本 ms|观察|
|---|---:|---|
|r / re / ren|419 / 413 / 370|前两项均为 renderer、renderingData。r、re 中 ref 第四，return 第五。ren 中 return 第三、RenderingData 第七、RenderPassEvent 第九|
|连续 ren|439|385 ms 样本还未见列表|
|renderingData.|440 / 419 / 430|前两次为重输点号，第三次紧接 Tab。perObjectData 第四|
|p / pe / per|454 / 372 / 372|5 → 4 → 1 项，首项均为 perObjectData|
|renderingData.perObjectData.|430 / 444|两次均紧接 Tab，HasFlag 第三|

## 同一按键方式的接受测试

数字为发出末键至发出 Tab 的毫秒数，控制末键按住时长，点号使用数字键盘小数点。按 Tab 后检查实际文本。各次为独立样本，非均值、固定阈值或首次绘制时间。前置编辑及候选历史可能影响结果。Rider 浮窗未进入主窗口截图或辅助功能树，排序用默认接受、方向键和前缀落字交叉验证。

|输入|Winc 未命中 / 命中|Rider 未命中 / 命中|
|---|---|---|
|快速 ren|142 / 417 renderer|未测失败 / 135 renderingData|
|renderingData.|117、270 / 388 cameraData|未测失败 / 118 perObjectData|
|连续 .per|152 / 416 perObjectData|未测失败 / 151 perObjectData|
|perObjectData.|172、308 / 411 CompareTo|59 / 75、168 位判断|

失败时 Tab 插入空白。另用 ASCII 文本输入点号后立即 Tab，Rider 第一层在 26 ms 成功，第二层在 16 ms 失败。自动化发起时间与应用处理事件时间有差异。

## 候选覆盖

Winc 滚动核对第一层共 12 项，依次为 cameraData、cullResults、lightData、perObjectData、postProcessingData、postProcessingEnabled、shadowData、supportsDynamicBatching、Equals、GetHashCode、GetType、ToString。Rider 这 12 项均实际补出，首选 perObjectData，向下选择还验证了 cameraData、cullResults、lightData 等。部分通过单独前缀验证，不能据此判断 Rider 的总数或固定顺序。

Winc 第二层共 19 项，依次为 CompareTo、GetTypeCode、HasFlag、Equals、GetHashCode、GetType、ToString、byte、char、decimal、double、float、int、long、sbyte、short、uint、ulong、ushort。录屏原首项 byte 现为第八。Rider 默认及向下 1、2 次分别生成 LightData、LightIndices、Lightmaps 的位判断，如 `(renderingData.perObjectData & PerObjectData.LightData) != 0`。输入 hasf 后 Winc 接受为 `HasFlag`，Rider 接受为 `HasFlag()` 并将光标放入括号。未枚举 Rider 全部模板或全局前缀候选。

两端测试后均用 diff 与原件核对。最终 SHA-1 为 3f2ff1ba4df01919fc6826479cc7b628ca3fa75d。

## 第二轮 · 上下文与后缀补全

上表保留为优化前的实测基线。Rider 的首选均为本机已有会话中的接受结果，没有清除历史，也没有证明其固定排序。JetBrains 的[类型匹配补全说明](https://www.jetbrains.com/help/rider/Coding_Assistance__Code_Completion__Smart.html)提到近期使用的适用符号可以被预选。这支持历史影响选择的解释，无法单独确定普通点号列表中 perObjectData 为首选的原因。

### Winc 实际操作

- 服务重启后输入 ren，首次即为 renderingData、renderer、return。前文有 renderingData.cameraData 的引用。
- 第一次输入 renderingData.，cameraData 第一，perObjectData 第四。输入 per、Tab 后紧接小数点，再返回同一接收者重新触发，perObjectData 第一。方向键选择也单独复现了这一变化。历史来自对已展示候选与文档变化的匹配，快速输入、粘贴或同一批次的修改可能误判。仅保留会话内最多 128 个上下文，重启清空。设置 WINC_UNITY_LSP_HISTORY=0 可禁用选择学习。
- 输入 renderingData.perObjectData.hasf 并确认，得到 HasFlag()，光标位于括号内部，出现 Enum flag 参数提示。输入 renderingData.log 得到 global::UnityEngine.Debug.Log(renderingData);。
- 独立触发第二层小数点时，145 ms 按 Tab 插入空白，165 和 187 ms 接受 CompareTo()。在上一步接受或删除与点号紧接的操作中，187、253、329 ms 都出现未命中。不同前置操作不能合并推断统一阈值。Rider 旧基线 59 ms 未命中、75 ms 命中，双方均为单次按键样本。
- 本机 Winc 发出 didChange 到 completion 约 120 ms。临时记录的首次成员访问从 didChange 到代理拿到后端结果约 696 ms，第二层连续操作约 224 ms，独立热样本约 147–172 ms，均未包含后续增强和绘制。临时计时代码已移除。客户端未改动，尚未稳定达到 150 ms。
- 测试结束后已恢复源文件，校验与第一轮一致。

### 可复现的协议检查

在仓库目录执行 `python3 verify_completion.py /path/to/MMD4Unity`。模拟 120 ms 客户端等待后才开始计 RPC 耗时，见 [原始输出](adaptive-completion.txt)。仅在内存中应用编辑。原 322 脚本不声明 snippetSupport，仍返回 12、19 个成员，点号 RPC 分别为 50.2、27.7 ms。原 336 并发场景的补全 RPC 为 37.2 ms。这些数字不能代替按键到界面的延迟。

|能力|本轮实现与验证|边界|
|---|---|---|
|排序|局部近期引用、简单赋值目标类型、选择历史。GUI 与单测|按名称和已解析类型估计，不推断复杂泛型、lambda 或重载中的预期类型|
|方法调用|独立语句补括号，已知无参时光标移到括号外。GUI 与单测|已有括号、服务端自带编辑、委托赋值等保留原结果|
|条件和循环|布尔 if、else（取反）、do、while，数组与常见集合 foreach。协议与单测|只处理能识别类型的简单接收者链|
|枚举|DLL 中读取 System.FlagsAttribute。非零标志生成按位交集判断，零值和普通枚举使用相等判断。协议验证|独立行生成 if 块，在 if 条件里插入表达式。组合掩码按任一位匹配|
|变量与日志|var、log、logwarn、logerror。log 经 GUI 展开|独立语句，不重写任意嵌套表达式|

范围参照 [Rider 后缀模板](https://www.jetbrains.com/help/rider/Postfix_Templates.html)。尚未实现 Rider 完整的预期类型推断、自动委托生成、对象初始化器成员筛选和用户自定义模板。
