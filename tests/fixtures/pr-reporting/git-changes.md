<!-- helm-valuetrace:pr-report:v1 -->

## Helm ValueTrace

**Status:** Configuration changes detected

**BASE:** `9de502fc529dc39f620490f45f2cd43ef8694628`  
**HEAD:** `dc925142ee02ec2b89133bf6c6ea5f05120e0d2e`

**Helm semantics:** BASE 4; HEAD 4.

**Total changed paths:** 3

| Change dimension | Count |
|---|---:|
| ADDED | 0 |
| REMOVED | 0 |
| MODIFIED | 3 |
| TYPE_CHANGED | 0 |
| WINNING_SOURCE_CHANGED | 1 |
| CONTRIBUTING_SOURCES_CHANGED | 1 |

### Validation and policy findings

| Side | Status | Unknown | Reference missing | Schema errors | Policy denials |
|---|---|---:|---:|---:|---:|
| BASE | passed | 0 | 0 | 0 | 0 |
| HEAD | passed | 0 | 0 | 0 | 0 |

**Provenance complete:** BASE yes; HEAD yes.

### Changes

| Path | Changes | BASE value | HEAD value | Types (BASE → HEAD) | Winning sources (BASE → HEAD) | Flags |
|---|---|---|---|---|---|---|
| `password` | MODIFIED | `<redacted>` | `<redacted>` | string → string | `charts/app/values.yaml:2:11 (default)` → `charts/app/values.yaml:2:11 (default)` | sensitive values redacted |
| `ports` | MODIFIED | `[80,443]` | `[8080]` | array → array | `charts/app/values.yaml:3:8 (default)` → `charts/app/values.yaml:3:8 (default)` | — |
| `replicas` | MODIFIED, WINNING_SOURCE_CHANGED, CONTRIBUTING_SOURCES_CHANGED | `1` | `3` | integer → integer | `charts/app/values.yaml:1:11 (default)` → `snapshot/env/prod.yaml:1 (values-file)` | — |

### Contributing sources

- `password`: BASE contributors: `charts/app/values.yaml:2:11 (default)`; HEAD contributors: `charts/app/values.yaml:2:11 (default)`
- `ports`: BASE contributors: `charts/app/values.yaml:3:8 (default)`; HEAD contributors: `charts/app/values.yaml:3:8 (default)`
- `replicas`: BASE contributors: `charts/app/values.yaml:1:11 (default)`; HEAD contributors: `snapshot/env/prod.yaml:1 (values-file)`

**Comparison complete.** Displaying 3 of 3 changed paths.

Resolved Helm configuration only; this report does not predict Kubernetes runtime behavior.
