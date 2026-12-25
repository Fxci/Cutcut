# Cutcut Frontend Demos — 视觉打磨日志（Polish Log）

> 视口：桌面 `1440×900`（无头 Microsoft Edge `--headless=new`）+ 窄屏复查；因本机未装 Python `playwright`，按 `huashu-design` 降级规则采用原生无头 Edge 截原尺寸 PNG 并由独立视觉审校逐张检查。

## Round 1（首轮截图发现的最伤问题与修复）

### 方向一 · `dir-1.html`（物理卡点控台）
1. **窄屏横向溢出与步骤条折行**：`@media (max-width: 1080px)` 与 `640px` 网格轨道未用 `minmax(0, 1fr)`、缺少 `min-width: 0`，导致监视器右侧与第 5 列节拍格裁切。→ 已改为 `minmax(0, 1fr)`、给子容器加 `min-width: 0`、步骤键设为单行可滚动。
2. **15 格步进器高度不齐 & Drop 标尺错位 & Pad 08 配色冲突**：`.seq-ruler` 用 `space-between` 把 `Drop 124.2s` 放到 10–12 格上方；各格高度随柱高起伏；Pad 08 橙红底配薄荷绿 `+0` 刺眼。→ 已将 `.seq-ruler` 改为 15 列精确网格使 `▼ Drop 124.2s（08 ACE）` 锁死在第 8 格正上方，全部格块统一 `92px` 等高并内嵌 `36px` 柱槽，Pad 08 读数改为暖白 `#FFF4EE`。
3. **底部三栏高度不齐 & CLI 横向滚动条杂乱**：第 3 栏矮了 ~80px 且 `.cli-drawer` 截断带系统滚动条。→ 已将 `.rack-grid` 改为等高拉伸、主按钮 `margin-top: auto` 底部齐平、CLI 改为自然换行；主信号橙由 `#D64218` 压深至 `#C93B13` 提升白字对比度至 ~5.0:1。

### 方向二 · `dir-2.html`（暗房双视窗剪辑台）
1. **桌面网格被底部时间轴撑爆，右侧 360px 面板被挤出视口**：`.studio-shell` 缺显式列轨道、`timeline-dock` 缺 `min-width: 0`，导致 `.filmstrip` 把整屏撑到 ~2100px。→ 已补 `grid-template-columns: minmax(0, 1fr); max-width: 100vw;` 与 `min-width: 0; overflow: hidden;`，把横向滚动严格关在 `.tl-tracks` 内部。
2. **窄屏大画幅预览窗塌陷成黑块**：`.cinema-canvas` 在 `height: auto` 模式下 `height: 100%` 塌陷为 `0px`。→ 已在 `≤1024px` 设为 `width: 100%; height: auto; aspect-ratio: 16/9;`。
3. **V1 `DROP` 片段与 A1 `Drop 124.2s` 竖线未对齐**：A1 写死 `left: 67%`。→ 改为读取 V1 `DROP` 片段的像素位置动态同步 `bgm-track` 宽度与 `Drop` 标线。

### 方向三 · `dir-3.html`（瑞士大字分步向导）
1. **窄屏头部步骤条撑宽导致标题与按钮右裁切**：已改为 `minmax(0, 1fr)` + 头部 `.stepper` 单行横向滚动。
2. **中文断词「镜/头」、绿色对比度不足 AA（4.11:1）及标签遮挡 CS2 雷达**：已将 `--crosshair` 压深至 `#097A50`（白字对比度 5.37:1）、标题在逗号后自然换行、`保留上片` 角标移至右上角避开左上小地图雷达。
3. **卡片缺时长/拍点数据、文字高度参差与次按钮层级偏弱**：已为每张卡补齐等宽指标行（`时长 / 拍点 / 倍速`）、AI 说明 2 行截断对齐，`启动 CS2 + OBS 自动录片` 升级为粗黑框按钮，左栏收紧垂直间距。

## Round 2（二轮复检与最终收尾）
- **`dir-3.html`**：桌面端零缺陷通过。
- **`dir-1.html`**：3 项主要缺陷全部解决；顺手把 `.cli-drawer` 改为 `word-break: normal; overflow-wrap: anywhere;` 避免词中断行。
- **`dir-2.html`**：桌面三栏结构与窄屏预览均已恢复；检出 2 处细节——`.filmstrip` 缺 `position: relative` 导致 `Drop` 线右偏 98px，及淘汰列表的「恢复」按钮被挤压成 2 行竖排。→ 均已补齐 `position: relative` 与 `white-space: nowrap; flex-shrink: 0;`，并重截最终图验证。
- **跨方向核验结论**：三版在骨架结构、色彩温度与核心交互对象上完全独立（暖铝硬件控台 / 电影暗房三栏+底轨 / 瑞士纯白分步向导），非换皮。
- **环境说明**：Windows 无头 Edge `--headless=new` 桌面最小布局宽约 500px，窄屏 375px 真实断点在用户浏览器 DevTools 中效果准确；未做 Python `playwright` 自动化 `design_lint.py` 数值检测。

## Round 3（正式融合落地 · `src/cutcut/web/` 实机 API 视觉审校）
- **融合形态**：方向一主控台骨架 + 方向三 Step 2 候选高光卡片墙，直连真实 FastAPI `/api/bootstrap`、`/api/doctor`、`/api/studio/load-workspace`、`/api/studio/beat-preview` 与 `/api/studio/thumb`（全部 22 张 CS2 实机缩略图离线裁切成功）。
- **离线提速修复**：移除阻塞国服网络的 Google Fonts 外链，切换 Windows 本地清晰无衬线/等宽字体栈，实现本地零外网瞬开。
- **首轮审校发现并修复**：
  1. Step 4 `硬件编码器` 下拉因默认配置为 `auto` 而未列选项导致空白，且顶部徽标写死「RTX NVENC」与 `0/4` 体检矛盾 → 补齐 `auto（优先 NVENC）` 选项并按真实 `/api/doctor` 状态动态切换徽标。
  2. Step 3 第 3 栏长导演摘要把主操作按钮顶出 900px 首屏 → 摘要框设 4 行滚动容器并微调风格卡间距，首屏完整露出全部风格卡与双操作按钮。
  3. 顶部节拍尺 `Drop` 标牌未对准 08 号鼓点、监视器底栏目标拍截断、Step 3 等效命令词中折行、`-0ms` 负零显示及 BGM 跨机绝对路径 → 改为按列百分比锁死 `Drop` 标牌于 08 号正上方，统一 1 位小数展示、归一化 `0ms`、改用 `overflow-wrap: break-word`、按文件名自动匹配本地 `bgm/` 曲目。
  4. Step 1 第 2 栏输入控件等宽对齐、Step 2 卡片标题统一两行最小高度保证每行指标与理由基线齐平。
- **二轮复检结果**：4 个步骤页面（Step 1~4）全部 **PASS**，零高/中危缺陷。
