# Direction Approved — Cutcut Studio Frontend UI

- **展示的三方向初稿与截图**：
  1. 方向一（物理卡点控台）：`design-demos/dir-1.html`（`design-demos/shots/dir-1-final.png`）
  2. 方向二（暗房双视窗剪辑台）：`design-demos/dir-2.html`（`design-demos/shots/dir-2-final.png`）
  3. 方向三（瑞士大字分步向导）：`design-demos/dir-3.html`（`design-demos/shots/dir-3-final.png`）
- **用户选择原话**：
  > 「选方向1，但是选片录片模块的候选高光展示采用方案3的挑选与录制的候选高光展示的UI设计。」
- **混合落地方案**：
  - **主骨架与视觉系统（方向一）**：暖工程铝灰机壳 `#ECE8E0` / `#E2DDD3` + 哑光碳黑监视器 `#14161A` + 国际信号橙 `#C93B13` + 仪器绿 `#187A54`；顶部 4 步硬件分段键 + 环境体检按钮；上部凹陷监视器与 15 格 105 BPM 交互式节拍步进轨（签名物件）；下部模块化控台机架。
  - **Step 2 选片录片模块融合（方向三）**：采用方向三的宽敞 16:9 候选高光卡片墙，右上角状态签（避开 CS2 左上雷达）+ 标题 + 等宽指标行（`时长 / 拍点 / 倍速`）+ 2 行截断 AI 选片/淘汰理由 + 顶部带实时计数的药丸筛选器（`已选上片` / `全部候选` / `已淘汰`）与强对比黑框录制控制。
  - **落地位置**：正式接入 `src/cutcut/web/`（由 `uv run cutcut ui` 启动），完整打通多局导入解析、选片与 CS2/OBS 录制、风格库与 BGM 节拍/AI 导演编排、60fps 卡点微调与压制导出、`cutcut doctor` 环境体检与配置保存。
