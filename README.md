# PhotoWorkbench — 统一本地照片工作台

整合了手机高速导入、AI 截图清理、真实日期重排与照片/视频查重四大核心能力（统一端口 `http://127.0.0.1:8780`）：

1. **📱 手机导入归档**：苹果原生 **AFC 极速通道**（支持 iPhone 16 Pro Max 等全系，亦兼容安卓 MTP 与本地目录），自动穿透所有 DCIM 日期子目录，按真实拍摄/创建媒体日期归年份，自动分流截屏与实况，支持校验落盘后可选自动删原图。
2. **✨ AI 截图与杂图清理**：内置 **`gemini-3.5-flash-lite`** 与 Windows 离线中文 OCR，支持 **5 大分桶**（含 **`E_实拍照片`** 保护微信存图不误伤）、紧凑网格批量标记、全屏键盘极速审核（`A/←` 删、`D/→` 留、`1-5` 改桶、`Z` 撤销）、一键移入 Windows 回收站。
3. **🕒 真实日期重排**：用 PyAV (FFmpeg) + EXIF + HEIC + LIVP 扫描任意已有年份文件夹，精准修正错位年份并同步对齐 `mtime`。
4. **🔍 查重清理**：同时支持 **100% 字节精确去重（SHA-256，涵盖所有照片、MP4/MOV 视频与相机 RAW）** 和 **跨格式/跨压缩视觉相似去重（dHash + aHash 多段索引 + SQLite 缓存）**，内置智能保留规则、后端强制每组至少留 1 张、一键安全移入 Windows 回收站。

## 启动方式
双击桌面快捷方式 **`PhotoWorkbench 照片工作台`** 或双击 [start_workbench.bat](file:///c:/Project/PhotoWorkbench/start_workbench.bat)。
