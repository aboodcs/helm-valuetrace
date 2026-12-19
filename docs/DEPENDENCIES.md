# Dependencies

Facts from PyPI on 2026-12-12. A new library must have a compatible license, a release in the
last 12 months, wide use, a small install, and support for Linux, macOS, Windows and Python
3.10 to 3.14. We prefer the standard library.

## What we use

| Package | Range | License | Why |
| --- | --- | --- | --- |
| PyYAML | `>=6.0,<8.0` | MIT | Reads YAML and gives the line of every node. |
| jsonschema | `>=4.18.0,<5` | MIT | Checks `values.schema.json`. |
| referencing | `>=0.28.0,<1` | MIT | Resolves references inside schemas; jsonschema needs it anyway. |
| textual (terminal UI only) | `>=8.2.8,<9` | MIT | Screens, tables and keys. |
| cryptography (optional `github-security`) | `>=50.0.0` | Apache-2.0 or BSD | Only for the advanced pull-request parts. |

Typo suggestions use `difflib` from the standard library.

## Looked at and not added

| Candidate | Would replace | Why not |
| --- | --- | --- |
| ruamel.yaml 0.19.1 (MIT, 2026-01) | PyYAML | It follows YAML 1.2. Helm's reading is neither pure 1.1 nor 1.2, so our number and key rules would still be needed. |
| semantic-version 2.10.0 (BSD) | Our version-range check | Last release in May 2022. Our check is compared with Helm itself. |
| rich 15.0.0 (MIT, 2026-04) | The text table of the command line | Adds three packages to replace about 55 lines, and changes the output. |
| typer 0.29.3 (MIT) | argparse | Needs Python 3.11 and brings pydantic. |
| click 8.5.1 (BSD-3) | argparse | Every command would be rewritten for the same result. |
| rapidfuzz 3.14.7 (MIT) | difflib | Needs Python 3.11; 4 MB for one suggestion. |
| deepmerge 4.0.1 (MIT) | Our merge | It cannot follow Helm's rules for `null`, globals and subcharts, or keep the source of a value. |
| pytest-textual-snapshot 1.1.0 (MIT) | Our screen tests | Last release in January 2025. |

Result: **no library added today.**

Test-only note: `pyte` (LGPL-3.0, last release 2023) was already used by the terminal UI tests.
It is not installed for users.
