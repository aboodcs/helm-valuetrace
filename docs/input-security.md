# Local input and witness export policy

Directory chart capture applies the root `.helmignore` before values, schemas,
templates or dependencies reach analysis. The same selected private snapshot is
used by resolution and rendering. Root rules also cover nested paths; a child's
own ignore file is not reapplied when loading that child through its parent.
Explicit `-f`, reference and `--set-file` inputs remain user-selected sources and
are not filtered by chart ignore rules. Default Trace now uses this bounded
snapshot too; its requested source labels and line attribution remain intact.

On POSIX, matching follows Helm3.21.4/4.3.0's Go `filepath.Match` behavior for
exact/anchored paths, basename globs, classes, escapes and directory pruning.
The actual leading-`!` behavior is not Git's last-rule-wins negation. Double-star
and malformed patterns fail explicitly. Multiple leading slashes, invalid UTF-8
and patterns invalidated by prefix/suffix processing are refused rather than
approximated. Ignore controls are bounded to64KiB,1024 rules and1024 characters
per rule; cumulative matching work is bounded. Fixed `HELMIGNORE_*` or
`INVALID/UNSUPPORTED_HELMIGNORE_*` diagnostics contain no pattern contents.

Ignored regular content is not opened; ignored directories are not traversed.
Encountered symlinks and special files still refuse safely. Captured ignore
control bytes are reused without rereading the original. Selected data is private
and subject to the existing input size/file/depth and mutation checks.

Raw `.tgz` Trace retains archive semantics: it securely extracts and captures
members without applying directory `.helmignore` rules. Helm does not evaluate
those rules in archives. Packaged render/experiment inputs remain outside their
existing supported scope; this correction adds no package compatibility.

A file given with `-f`, `--set-file`, `--reference-values`, `--before-values` or `--after-values` may
also be a pipe: `<(command)`, `/dev/stdin` or a named pipe. It is read once, when the command
line is parsed, up to 8 MiB, into a private copy (file 600, folder 700) that is deleted when
the program ends, also after an error, Ctrl+C or SIGTERM. The copy is shown as `<pipe 1>`,
`<stdin>` or the name of the pipe. The same pipe twice is refused, because the second read
would be empty. A silent pipe says what it waits for after 3 seconds and ends after 120.
Devices and sockets are refused by name, except `/dev/null`, which is an empty file. An export
cannot name a pipe, so `--export-witnesses` and `--export-reduction` need real files: save the
output first (`command > saved.yaml`).

Implicit chart inputs (metadata, default values, schemas, subcharts and inspected
templates) must be regular files and directories. Symlinks, special files and
changing files fail closed. Opens walk directory descriptors without following
links; files are checked before and after opening and after bounded reading.
The same rule applies to ancestors of implicit inputs. An explicitly selected
Trace chart, archive, values file, reference or `--set-file` path is canonicalized
once at that user-selected boundary. That permits intentional external files;
it does not authorize links discovered inside the chart. Rendering and experiment
snapshots retain their stricter policy rejecting symlink input paths.

Values files may contain multiple mapping documents. Later documents recursively
merge mappings; scalar and array assignments replace the earlier value. Ordered
files and overrides retain Helm precedence. Chart-default coalescing remains a
separate step. Winning source locations are retained for file-level provenance;
the public API does not expose a separate history for every YAML document.
Unsupported structures, YAML tags, cycles and inexact large integers fail explicitly.
Number and Boolean keys become text as in Helm; null, list and mapping keys fail.
Values and their reported sources are compared with real Helm 3.21.4 and 4.3.0.

Packaged dependencies (`charts/*.tgz`) are read for Trace and `diff` only. They are
unpacked into a private temporary folder with limits on size, file count and number
of packages; absolute paths, `..` and links inside an archive are refused. Render and
experiment commands still refuse packaged dependencies.

Rendered manifest numbers have a separate policy: exact signed 64-bit integers
are preserved, including CRD OpenAPI bounds and custom-resource fields above
2**53. YAML and structured adapters share that range; larger integer literals
are explicitly unsupported. Finite floats remain supported without converting
out-of-range values to integers. This does not validate a complete CRD schema or
establish API-server admission. Values coalescing retains its float64 precision
boundary. API-version, identity, scope and observation consistency checks still
apply to every resource.

Captured rendering observations must contain compatible Helm/control metadata,
valid JSON-compatible Kubernetes resource documents and matching, unambiguous
identities. Invalid adapter results cannot establish reproducibility, impact,
diagnostic or experimental evidence. A valid empty render remains supported.

External `apiVersion` headers use either a version alone or a nonempty
`group/version` pair. Group syntax follows Kubernetes DNS-1123 subdomains;
versions follow the DNS-1035 labels used for CRD version names. This allows alpha,
beta and arbitrary valid custom version names. Syntax validation has no built-in
group allowlist. Resource scope still needs a known built-in scope or a rendered
CRD; an unknown scope is explicitly unsupported, never guessed. These are
structural/identity checks, not served-version discovery, OpenAPI validation or
proof that an API server will accept an object.

Complete successful adapter observations require compatible schema/context/version,
a fingerprint and validated resource identities. The only informational diagnostic
currently permitted on success is `HELM_DIAGNOSTICS_WITHHELD`. Fatal or unknown
diagnostics contradict success and are rejected, rather than sanitized into an
apparently successful observation. Incomplete success is unusable evidence.
Failed observations must be incomplete and contain neither resources nor a
fingerprint; their diagnostics remain confidential. All dependent engines share
this capture boundary and return inconclusive results for invalid observations.

The naming references are Kubernetes'
[group/version parser](https://github.com/kubernetes/apimachinery/blob/master/pkg/runtime/schema/group_version.go)
and [CRD validation](https://github.com/kubernetes/apiextensions-apiserver/blob/master/pkg/apis/apiextensions/validation/validation.go).
The low-level parser also permits internal empty forms; external rendered objects
must supply meaningful components.

Template inspection permits at most 4,096 entries, depth 64, 8 MiB per file,
32 MiB total content and 100,000 references. It has a cooperative 20-second
processing deadline. Special files are rejected before opening; a Python thread
timeout is not used to interrupt filesystem reads. Kernel stalls on otherwise
regular local or network filesystems are not covered by that deadline.

Explicit witness exports create a new private directory (0700) and files (0600).
Each file is written and synced privately, then linked into its final name without
replacement. `index.json` is published last and marks a complete export. Handled
errors and interrupts clean the incomplete destination. Filesystems without the
required atomic hard-link operation fail closed. SIGKILL, power loss or a crash
can leave a private incomplete directory; an absent completion index means it
must not be treated as a completed witness. Exported overlays contain sensitive
configuration paths and must remain local.

These controls are not an OS sandbox. They do not provide a globally atomic
snapshot of several changing files, protect against hostile same-user or
privileged mutation, or impose hard memory/CPU limits on trusted Helm execution. (The unused-values check of the
terminal app does limit the memory of its Helm processes, on Linux.)
Use local regular files, a trusted Helm executable and an isolated environment
for untrusted charts. No cluster access or dependency downloads are needed.
