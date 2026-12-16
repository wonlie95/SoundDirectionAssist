# 声纹辩位辅助器 · SoundDirectionAssist

面向听障玩家的 Windows 7.1 声音可视化工具。通过 WASAPI 回环读取播放设备各声道的响度，在屏幕中心周围显示细圆弧。声音越响，对应圆弧越长、颜色越接近高音量色。

[下载 Windows x64 版本](https://github.com/wonlie95/SoundDirectionAssist/releases/latest) · [反馈问题](https://github.com/wonlie95/SoundDirectionAssist/issues)

## 快速开始

1. 下载 Release 中的 EXE 并运行。勾选演示模式可先预览圆弧。
2. 关闭演示模式，让游戏输出到已配置为 7.1 的播放设备。在软件中选择同一设备的「扬声器回环」，例如 VoiceMeeter Input。
3. 按 **F8** 开始或停止。校准时取消「启动辅助时最小化」，打开实时响度，调低播放音量后点击「依次测试 8 声道」。黄色线表示触发阈值。
4. 调整阈值、灵敏度、颜色和 3–15 Hz 刷新频率。设置保存在本机 `%APPDATA%\SoundDirectionAssist\settings.json`。

## 使用限制

- 程序按声道响度显示方向，无法识别具体声源或从立体声恢复真实的后方声道。低频通道没有固定方向，默认隐藏。
- 建议使用无边框窗口。瓦罗兰特鼠标限制按前台窗口标题匹配，切出或停止时释放。F8 注册失败时自动最小化和锁鼠标均停用。使用前请核对游戏对第三方工具的规定。

## 源码运行与打包

在 Windows x64、Python 3.12 环境中运行以下 PowerShell 命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
.\.venv\Scripts\python.exe -m pip install pyinstaller==6.21.0
.\.venv\Scripts\python.exe -m PyInstaller --onefile --windowed --name SoundDirectionAssist app.py
```

项目源码采用 [MIT 许可证](LICENSE)。第三方依赖遵循各自的许可证。
