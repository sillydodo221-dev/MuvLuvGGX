# Muv-Luv GG X Assistant · Disclaimer and guide

> Open Announcements to read this startup notice again.

## Disclaimer

1. This unofficial automation tool runs locally. Read the terms for your version of the game before use.
2. Using third-party automation may affect your account standing.
3. The assistant connects to your device via local ADB. Keep the extracted folder private. It contains runtime logs.
4. The assistant uses screenshots, image recognition and simulated ADB input.
5. The MIT license covers code and configuration the project has the right to license. See THIRD_PARTY.md for MaaFramework, MFAAvalonia, other dependencies and icons.

## How it works

| Component | Details |
| --- | --- |
| Automation | MaaFramework, open source by MaaXYZ |
| Interface | MFAAvalonia, open source by MaaXYZ |
| OCR | PaddleOCR PPOCRv4 Simplified Chinese model |
| Connection | ADB to an Android emulator or device in 1280×720 landscape |
| Input | Capture → template matching and OCR → simulated taps. No code is injected into the game process. |

## Daily routine

Launch → mining rewards (free, plus 1–3 optional diamond claims) → extracurricular activities → character upgrades → simulation battles and story skips → ranking rewards → suppression battle → campus dates (beta) → optional labyrinth → tactical exercises → daily rewards

- Diamond mining is off by default. Enabling it may spend diamonds.
- Run daily rewards last. It completes outstanding tasks before collecting daily, weekly and achievement rewards.
- The assistant only collects rewards on recruitment pages. It does not recruit or spend tickets.
- Network errors, white screens, freezes and crashes trigger a restart. On unknown screens it tries Close, Cancel, Home and the upper-left Back button in order.

## Before you start

1. Set the game to Simplified Chinese and 1280×720 landscape. Enable ADB debugging.
2. The Windows package includes Python, dependencies and OCR models. Install .NET Desktop Runtime 10.0 x64, extract all files and open Muv-Luv.exe. See README.md for other editions.
3. Run Launch game by itself first and check that the home screen appears.


For questions or bug reports, email [19862921389@163.com](mailto:19862921389@163.com)
