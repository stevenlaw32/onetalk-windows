# OneTalk for Windows

说话，代替打字。OneTalk 是一款 Windows 桌面语音输入工具：按下全局快捷键或点击悬浮球开始说话，实时识别后由大模型整理成通顺的文字，自动复制或智能粘贴到当前输入框。

## 产品亮点

- 随处可用：全局快捷键或悬浮球一键起停，微信、浏览器、Word、记事本等任意输入框都能用
- 实时反馈：识别状态通过悬浮球和语音、文字、跑马灯三种浮窗展示，不打断当前工作
- 识别更准：支持阿里云、腾讯云语音识别，可开启双通道交叉校对
- 文字更顺：大模型自动去口癖、补标点、整理语句，兼容 OpenAI、智谱、Anthropic、Azure 等协议
- 越用越懂你：增强词让识别优先命中专有名词；纠错对分 Hard（直接替换）和 Soft（交给模型判断）两种模式
- 安静常驻：托盘常驻、单实例运行、关闭窗口后后台继续工作

## 使用方式

1. 安装并启动 OneTalk，打开设置面板
2. 在设置页填入你自己的语音服务凭证和 LLM 的 API Key
3. 按 Ctrl+Shift+Z 开始说话，再按一次结束，整理后的文字会进入剪贴板，开启智能粘贴后会自动粘贴

Lite 设置面板包含两个页签：设置（语音服务凭证、LLM 模型、通用设置）和热词库（增强词、纠错对）。

## 系统要求

64 位 Windows 10 22H2 或 Windows 11。

## 凭证与隐私

本项目不内置任何密钥，需要你自备语音服务和 LLM 的 API Key。

- 用户数据保存在本机 `%APPDATA%\OneTalk`，不会上传到本项目
- 日志默认不记录转写正文、完整 Prompt 或凭证
- 请勿把 API Key、识别历史或用户画像提交到 Git

## 开源版与调试后台

本仓库是 OneTalk 的开源版本，包含 Lite 设置面板和完整的语音输入核心管线。

另有一套面向开发者的可观测调试后台（Full UI），提供提示词调参、双通道详情、识别历史与延迟观测等能力，不包含在本仓库中。如果你有需要，欢迎在本仓库提交 Issue 留言，或通过 GitHub 个人主页上的联系方式给作者发邮件。

## 开发

```powershell
powershell -File scripts/bootstrap.ps1   # 创建 .venv 并安装依赖
.venv\Scripts\python.exe -m pytest        # 运行测试
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging/onetalk.spec
```

构建安装包前，先运行 `scripts/update_webview2_runtime.ps1` 从微软官方下载 WebView2 离线运行时（体积较大，不随仓库分发），再运行 `scripts/build_installer.ps1`。

更多说明见 `docs/`。

## 许可

本项目以 [GNU Affero General Public License v3.0](LICENSE) 发布。

你可以自由使用、修改和分发，但修改后的版本（包括作为网络服务提供时）必须以相同协议公开对应源码。

版权所有 stevenlaw32。
