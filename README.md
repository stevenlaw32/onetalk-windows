# OneTalk for Windows

Speak instead of type. OneTalk is a desktop voice input tool for Windows: press a global hotkey or click the floating ball to start talking, and your speech is transcribed in real time, cleaned up into fluent text by an LLM, then copied or smart-pasted straight into the active input field.

## Highlights

- Works everywhere: start and stop with a global hotkey or the floating ball, in any input field — WeChat, browsers, Word, Notepad, and more
- Real-time feedback: recognition status is shown through the floating ball and three overlay styles (voice, text, and marquee) without interrupting your current work
- More accurate recognition: supports Alibaba Cloud and Tencent Cloud speech recognition, with optional dual-channel cross-checking
- Smoother text: the LLM automatically removes filler words, adds punctuation, and tidies up sentences; compatible with OpenAI, Zhipu, Anthropic, Azure, and other protocols
- Learns your vocabulary: boost words make recognition favor your proper nouns; correction pairs come in Hard mode (direct replacement) and Soft mode (left to the model's judgment)
- Quietly resident: lives in the tray, runs as a single instance, and keeps working in the background after you close the window

## How to use

1. Install and launch OneTalk, then open the settings panel
2. Enter your own speech service credentials and LLM API key on the settings page
3. Press Ctrl+Shift+Z to start talking and press it again to stop; the cleaned-up text goes to the clipboard, and with smart paste enabled it is pasted automatically

The Lite settings panel has two tabs: Settings (speech service credentials, LLM model, general settings) and Vocabulary (boost words, correction pairs).

## System requirements

64-bit Windows 10 22H2 or Windows 11.

## Credentials and privacy

This project ships with no keys; you need to supply your own speech service and LLM API keys.

- User data is stored locally in `%APPDATA%\OneTalk` and is never uploaded by this project
- Logs do not record transcript text, full prompts, or credentials by default
- Do not commit API keys, recognition history, or user profiles to Git

## Open-source edition and debug backend

This repository is the open-source edition of OneTalk, including the Lite settings panel and the complete voice-input core pipeline.

A separate observability debug backend (Full UI) for developers — offering prompt tuning, dual-channel details, recognition history, latency monitoring, and more — is not included in this repository. If you need it, feel free to open an Issue here, or email the author via the contact details on the GitHub profile.

## Development

```powershell
powershell -File scripts/bootstrap.ps1   # create .venv and install dependencies
.venv\Scripts\python.exe -m pytest        # run tests
.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging/onetalk.spec
```

Before building the installer, first run `scripts/update_webview2_runtime.ps1` to download the official Microsoft WebView2 offline runtime (it is large and not distributed with the repository), then run `scripts/build_installer.ps1`.

## License

This project is released under the [GNU Affero General Public License v3.0](LICENSE).

You are free to use, modify, and distribute it, but modified versions — including when offered as a network service — must make the corresponding source available under the same license.

Copyright stevenlaw32.
