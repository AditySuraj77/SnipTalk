# SnipTalk

**SnipTalk** is a lightweight Windows desktop AI assistant that combines **instant screen snipping (`Ctrl+Shift+S`)** with **real-time, full-duplex voice** powered by the Gemini Live API. Snip any error, code snippet, or screen region and talk through the solution hands-free—no typing, file saving, or copy-pasting required.

---

## Why SnipTalk?

Debugging errors, reading unfamiliar UI, or troubleshooting Windows issues usually breaks your flow: take a screenshot, save it, upload it, and type out prompts. **SnipTalk** removes that friction—show the AI what is on your screen in one second and talk through the fix naturally.

## Key Features

* **Instant Multi-Monitor Screen Snipping (`Ctrl+Shift+S`):** Snapshot-first overlay across all monitors without self-capture or flicker.
* **Real-Time Two-Way Voice:** Full-duplex audio with live mic level meter, mute toggle, and instant **Spacebar interruption (barge-in)**.
* **Zero-Key Live Web Search & Page Extraction:** Queries StackOverflow, SuperUser, GitHub Issues, Bing, Google News RSS, and DuckDuckGo with SSRF-hardened webpage extraction when up-to-date answers are needed.
* **Private BYOK Storage:** Each user enters their own Gemini API key once—encrypted per Windows user via DPAPI (`%LOCALAPPDATA%\SnipTalk\secrets.dat`), with built-in **Change Key** and **Clear Key** controls.
* **Production Hardening:** Single-instance mutex guard and secret-redacting rotating logs (`%LOCALAPPDATA%\SnipTalk\logs\sniptalk.log`).

---

## Quick Start (Source)

1. **Install dependencies (Python 3.13 on Windows 10/11):**
   ```powershell
   python -m pip install -r requirements.txt
   ```
2. **Run the app:**
   ```powershell
   python main.py
   ```
   Enter your Gemini API key (from [Google AI Studio](https://aistudio.google.com/apikey)) when prompted or via **Change Key**.

## Run Tests

```powershell
python -u -B -m unittest discover -s tests -v
```

## Build Standalone `.exe` & Windows Installer

1. **Build `dist\SnipTalk\SnipTalk.exe`:**
   ```powershell
   python -m pip install -r requirements-build.txt
   python scripts/build_exe.py
   ```
2. **Build `Output\SnipTalk-Setup-1.0.0.exe` (requires [Inno Setup 6](https://jrsoftware.org/isinfo.php)):**
   ```powershell
   python scripts/build_installer.py
   ```
