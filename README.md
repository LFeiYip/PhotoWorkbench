# PhotoWorkbench — 统一本地照片工作台

整合了原 **iPhoneAutoArchive** 与 **ScreenshotTriage** 全部能力，只需打开一个网页（`http://127.0.0.1:8780`）即可完成照片管理全闭环：

1. **📱 手机导入归档**：走苹果原生 **AFC 极速通道**（支持 iPhone 16 Pro Max 等全系，亦兼容安卓 MTP 与本地目录），自动穿透所有 DCIM 日期子目录，按真实拍摄/创建媒体日期归年份，自动分流截屏与实况，支持校验落盘后可选自动删原图。
   * 导完新截屏后会出现 **联动按钮**，一键跳转 AI 截图清理这批新截屏。
2. **✨ AI 截图与杂图清理**：默认内置 **`gemini-3.5-flash-lite`**（Key 已保存在 `config.local.json`）与 Windows 离线 OCR，支持 **5 大分桶**（含 **`E_实拍照片`** 保护微信存图不误伤）、紧凑网格批量标记、全屏键盘极速审核（`A/←` 删、`D/→` 留、`1-5` 改桶、`Z` 撤销）、一键移入 Windows 回收站与按分桶整理。
3. **🕒 真实日期重排**：用 PyAV (FFmpeg) + EXIF + HEIC + LIVP 扫描任意已有年份文件夹，精准修正错位年份并同步修正文件修改时间 `mtime`。

## 启动方式
双击桌面快捷方式 **`PhotoWorkbench 照片工作台`** 或双击 [start_workbench.bat](file:///c:/Project/PhotoWorkbench/start_workbench.bat)。
