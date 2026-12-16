# 项目协作说明

## 目标与边界
- 本目录是 PDF 浏览与论文翻译桌面工具项目根目录；初始输入论文位于 `paper/`。
- 产品要求：快速阅读 PDF；原文/译文左右对照、仅译文阅读、译文 PDF 导出；用户自定义模型地址与 API Key；处理正文、表格和图内文字。
- 不初始化 Git 仓库，不自动提交或推送。未经用户同意，不将论文发送到第三方服务；用户主动点击翻译时使用其配置的服务。

## 文件与交付
- 正式源代码、必要测试、构建脚本及用户文档纳入正式版本管理准备范围。
- 构建工具、依赖环境、缓存和发布包放在 `local-only/`；临时验证、截图及实验放在根目录 `.agent-artifacts/`。二者均须被 Git 忽略。
- 提供便携版与 Windows 向导安装版，以及各自独立的一键打包脚本；默认安装路径 `D:\software`，创建快捷方式。
- 使用说明面向最终用户，保持简洁；开发与维护信息集中在本文件。
- 每个正式版本必须更新根 `CHANGELOG.md`，包含版本号/日期、新增、修复和必要限制；与README和第三方声明一起随包交付，不写开发日记。
- 当前用户约定：默认始终仅原文、工具栏折叠、上下连续阅读全文，首页最近文档、护眼和可保存笔记；互译支持多语种，但重点验收英文论文→简体中文，不能把其他语言说成同等验证通过。

## 架构与入口
- Python 3.12 x64；PySide6-Essentials 原生 Qt 界面，MuPDF 渲染/提取/导出，RapidOCR ONNX 本地识别。入口 `main.py`。
- 默认入口 `main.py` → `workspace.DocumentWindow` 多文档宿主，支持两组可移动标签/不同PDF左右并排；每标签一个 `ui.MainWindow(workspace=host)` 独立会话。文档间页码、缩放、笔记和线程不能混用；宿主按焦点统一路由快捷键，避免多个子窗口同时响应。直接 `ui.MainWindow` 仅保留单文档兼容/测试入口。
- `paperloom/ui.py` 负责单份文档窗口、配置与操作；`continuous_reader.py` 是连续阅读视口，仅渲染可见页和相邻页，48MiB图像缓存、限制像素，空译文用真实占位。`reader.py` 保留原单页实现供兼容参考。MuPDF 对象不能跨线程共享。
- `workers.py`：本地全文原文语境 → 默认2页有界并发（1–4），独立MuPDF/Translator、线程本地OCR → 仅图内/扫描疑难按需视觉 → 整段翻译并给保留理由 → 仅异常译块复核 → 一次候选排版/必要修复 → 页面立即缓存。不要恢复“全文多次模型概括+每页视觉+全页二次重译+重复preflight/final”串行链；实际用户已确认0.1.0该路线很慢且质量差。`providers.py` 将稳定全文参考放system前缀，邻页只作参考；部分合格响应保留，只补未合格块。
- 图页启用视觉时直接请求识别/翻译，避免先本地整页OCR（实测可达20秒）再视觉重复处理；视觉不可用才回退本地OCR。纯文本正文页两者都不走。
- 全文语境发送整篇原生可提取文本，即使只选择几页翻译；界面确认和README必须说清该发送范围。扫描页无原生文本时语境仅标缺失，页级OCR/视觉补救，不声称扫描全文语境已完整。
- `pdf_engine.py` 保护独立公式/图形；句内数学通过 `[[M0]]` 标记和原始字形PNG嵌入完整段落回流，精确保留每个标记；不是可搜索数学文本或整篇TeX重建。OCR短标签尽量按短语合并，平坦背景修复保留形态学检测的长直框线；复杂背景/无法容纳译文附文后补充页，保留原页对应。
- `pdf_engine.py` 的数学提取辅助：`math_layout.py` 保持原生行/表格数值列，必要时只连接跨块分母；`math_spans.py` 用rawdict chars精确拆出混入数学字体的英文；`math_render.py` 从原嵌入字体按get_texttrace原GID重绘，不能按Unicode P替代TeX求和或用union bbox截图卷入邻文。`glyphs.py` 按局部字符核心碰撞，不按上升部大span矩形全页误判。密集表只翻文字cell，纯数值原位留，代码语句绝不段落回流。
- `region_ocr.py` 按位图bbox（拼接/重叠合并、必要分块）识别，坐标转换用pix.x/y；只在无有效图且矢量图/扫描等条件退回整页，不把0检测当完整图文覆盖证明。
- `block_cache.py` 成功译块存 `translation-blocks.sqlite3`，源文/公式mapping/全文context/服务语言设置作为身份，Key不入库。模型成功块即时保存，review/repair完成后刷新；排版版本变化可以复用译文，force主动重译跳过。该库含论文文本，不能当无敏感用户账本随包分发。
- `fonts.py` 内置Noto Serif CJK SC，以FontTools按字集子集、`retain_gids=True`、不重复recalcBounds，去除未用Unicode别名；有效六大写子集前缀避免再次子集，最多8项/16MiB不可变bytes缓存，每调用新Archive。否则可能首字/兼容字错误或字体计算极慢。`compose_page` 复用已拟合候选PDF，不重新HTML排版；保留fallback子集仅处理非subset字体。
- `services.py` 用当前Key/地址拉模型列表与实际短模型连接测试（可含本地合成图片，不发送论文）；列表不支持时可手动模型。后台线程不能未结束就销毁。
- `library.py` 最近20份文档；`notes.py` 内容摘要绑定笔记，显示坐标导出经derotation，原PDF不改；默认连续阅读的 annotations 只内存绘制，由NoteStore恢复。
- `usage.py` 的 `usage.sqlite3` 累计所有生成请求，`pricing.py` 的 `pricing.sqlite3` 保存服务地址/协议/精确模型费率。输入已含缓存，未知用量/价格不得当0；价格按请求时快照。公开OpenRouter价格仅参考，来源/时间显示且需确认，非第三方账单；当前未能在线核实官方现价，不硬编码声称实时数值。
- `storage.py` 使用 Windows DPAPI 加密 Key，页缓存原子写入；缓存含论文文本且不加密。配置协议/地址/模型/语言/OCR/视觉/术语以及版面版本均影响缓存命名，Key 不进入命名。更改排版语义须更新缓存 `VERSION`。

## 开发、运行与构建
- 创建环境：`python -m venv local-only/venv`；安装 `local-only/venv/Scripts/python.exe -m pip install -r requirements-dev.txt`。
- 开发运行：`local-only/venv/Scripts/python.exe main.py`，可传 PDF 路径。
- 测试：`local-only/venv/Scripts/python.exe -m pytest`。`pyproject.toml` 将缓存放 `local-only/pytest-cache`，临时数据放 `.agent-artifacts/pytest-temp`；`tests/conftest.py` 隔离所有用户数据，不让模拟请求污染真实账本。测试覆盖阅读/上下文/传输/用量/笔记/版面安全。
- 发布烟测：`main.py --self-test <输出目录>` 离线合成PDF验证OCR、宋体子集、笔记和SQLite；冻结exe同参数可验证动态模块。`--smoke-test <截图路径>` 打开可选PDF后截图退出；真实GUI仍需操作和看图，不可只凭入口启动判断通过。
- 两个独立入口：`build-portable.cmd`、`build-installer.cmd`。自动化可设置 `PAPERLOOM_NO_PAUSE=1`；共享实现 `scripts/build.ps1`、`scripts/package.py`、`scripts/paperloom.spec`。产物 `local-only/releases/`，构建目录 `local-only/build/`。
- 便携包采用 PyInstaller onedir（非 onefile），自带 Qt、Python、OCR 模型和 ONNX DLL；exe 旁 `portable.flag` 决定使用旁边的 `data/`。安装版不包含该标记，数据位于 `%LOCALAPPDATA%/PaperLoom`。
- 安装包使用 Inno Setup 6 `ISCC.exe`，按当前用户安装，默认 `D:\software\PaperLoom`，有快捷方式。缺编译器时脚本明确失败，不自动执行下载工具。2026-12-15 已在用户授权下运行 `scripts/get-inno.ps1 -ExtractPortable`：官方6.7.4固定SHA256与Authenticode通过，以 `/PORTABLE=1 /CURRENTUSER /NOICONS` 准备在 `local-only/tools/inno/`，不作全局安装。中文向导文本在 `scripts/languages/`，带来源/摘要，安装包不带portable标记或用户数据。
- 只读取静态图像，不需要 OpenCV 视频 FFmpeg DLL；打包可排除此项，但保留 OCR 模型、推理 DLL 与数值计算库。
- 正式发布前需选择项目许可证，并满足 PyMuPDF/MuPDF AGPL 或商业授权、Qt LGPL 等条件；原始 notices 与补充许可证由脚本随包收集，见 `THIRD_PARTY_NOTICES.md`。

## 验证原则
- 以 `paper/` 中论文验证多栏布局、公式、表格及图内文字；不把原文占位或模拟翻译称为真实模型翻译。
- 验证可用内置模型经文件桥接输入真实译文，不调用或复用开发工具凭据；本地模拟接口只证明传输/GUI 链路，不证明模型翻译质量或在线视觉 API。
- 字体重复嵌入会使多文字块中文译文异常膨胀：写页和最终导出须 `subset_fonts(fallback=True)` 后 `garbage=4, deflate=True` 去重；避免回退到逐块嵌入全量 CJK 字体。
- 段落以原生多行block整体为主：同基线粗体引导语与正文先合并，首行缩进/居中短尾行不得拆半句；表格单元格/图标签和不同栏不能误并。借鉴用户旧版PDFTranslator有效机制，不迁移其UI、钱包、凭据或商业模块，不改旧仓库。
- 验证标准以实际速度、中文整句连贯与可读排版为先；单测数量、完整JSON或overflow=0不能代替最终PDF效果验收。改动前后计时必须同负载，区分本地生成、内置模型文件桥接及真实在线延迟。
- 页内脚注上标不是段落代表字号：从最长文本 span 取字号；数学字体与邻接下标必须保留，不能被整个段落擦除。
- 重点验收英译中：可用隔离内置模型按实际prompt/全文15页brief文件桥接，再逐页翻译/复核；不可将模拟Key或离线桥接当在线API验证。独立产品验收与实现分离，结果需实际看图/测响应再采纳。
- 0.1.3：paper六篇111原页由隔离内置模型文件桥接全文翻译，逐页生成审计无失败/空页/内部数学token，源SHA不变；完整PDF在 `local-only/translated-papers/`，测试/请求/响应/版面迭代临时归 `.agent-artifacts/corpus-validation/`，后者不是长期知识依据。原0.1.2 Attention4的6处正文回退已在当前源文回归，完整第4页原位中文且0附页。原矩形误判改局部glyph core，补充页必须重绘inline数学不能直接html.escape。
- 全量视觉迭代发现且已回归修复：公式union截图掺邻行英文、TeX求和P编码与负指数−缺失、DETR代码赋值段落回流、GLIP/KP数值表整行回流、Harness等号/邮箱规则漏字段。原GID必须保留，数字表按原native line/cell原位不重排；代码检测不能匹配“class label(”或论文“cnns.”；单次检查通过不可代表任意复杂图都正确。
- 210自动测试通过；六篇所有页面缩略图看过，重点7页公式/负指数/代码/密集表的既报P1经独立复验不再出现。剩余4个小字段安全附页（AF2S3Net+2、DETR+1输出页），其余四篇页数不变。仍不声称所有图内文字无OCR漏检、逐字数学语义证明、线上服务速度/费用或跨机全部验证。
- 区分自动测试、打包验证与实际 GUI 运行结果；明确模型、OCR、复杂布局的能力限制。此版本不保证数学 LaTeX 语义正确或所有图内文字都完整识别。
- 修改本文件前重新读取，保留其他会话修改；随着实现补充经过验证的运行与构建命令。
