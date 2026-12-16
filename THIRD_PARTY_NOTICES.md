# Third-party notices

PaperLoom uses third-party components. This document is a component summary, not a replacement for their licenses and not a grant of a license to PaperLoom's own source code. The release includes the license/notice files available in the installed component distributions under `_internal/licenses/`.

| Component | Purpose | License / important conditions |
|---|---|---|
| PyMuPDF / MuPDF | PDF extraction, rendering and output | GNU AGPL v3 or commercial license from Artifex. A closed-source distribution requires an appropriate commercial license unless another applicable license grant exists. |
| PySide6 Essentials / Qt 6 / shiboken6 | Native desktop interface | LGPL v3 / GPL v3 / commercial licensing, with component-specific exceptions; preserve notices and the rights to replace/relink LGPL components. Qt DLLs are shipped separately, not statically linked into the executable. |
| RapidOCR ONNX Runtime | Local OCR pipeline and bundled models | Apache 2.0 (verify model notices as well as package code when redistributing). |
| ONNX Runtime | Local inference | MIT, plus its third-party notices. |
| OpenCV | Image processing | Apache 2.0 and bundled third-party notices. |
| NumPy | Image arrays | BSD-3-Clause, with bundled library licenses. |
| Noto Serif CJK SC | Bundled Chinese academic PDF typography | SIL Open Font License 1.1. The original font and license are shipped under `assets/fonts/`; generated per-page subsets are embedded in output documents. |
| FontTools | Font subsetting and Unicode mapping | MIT license. |
| Pillow | OCR image input support | HPND/Pillow license and bundled dependency notices. |
| HTTPX / HTTP Core | Configurable compatible service access | BSD-3-Clause. |
| Anthropic Python SDK | Anthropic Messages protocol | MIT, plus dependency licenses. |
| CPython | Application runtime | Python Software Foundation license and associated notices. |
| PyInstaller | Application packaging | GPL v2 or later with its bootloader exception; the exception permits bundled applications under their applicable terms. |

Additional transitive dependencies carry their own licenses. Inspect the included original license files for authoritative terms and copyright notices.

## Before public or commercial distribution

The current code is a development release. This project has **not** selected a license for its own source, published an AGPL corresponding-source offer, or obtained an Artifex commercial license as part of this task. Do not interpret the generated local package as legal clearance for closed-source or public distribution. Decide the project's distribution license, satisfy the AGPL/commercial and LGPL obligations, and provide any required corresponding source and component replacement information before distributing it externally.

Input papers remain the property of their respective authors/publishers. No rights to redistribute the sample papers are implied; they are not included in the application packages.
