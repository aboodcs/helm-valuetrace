# Security

## Supported versions

Only the newest release gets fixes: 0.3.x.

## Reporting a problem

Please do not open a public issue for a security problem. Use **Report a vulnerability** on
the repository's Security tab if it is offered; otherwise contact the owner (`aboodcs` on
GitHub) and ask for a private channel. Say what you ran, with which versions, and what
happened. Do not send real secrets: a made-up value shows the problem just as well.

## What the tools do and do not do

Short version: they read your files and never change them, hide secret-looking values by
default, and contact no cluster. `--usage`, `--where` and the Unused view run
`helm template`, which runs the chart's templates; use them only on charts you trust.
`history` runs `git` to read local commits, with everything a repository could configure to run
a program or use the network turned off.
The details, with what was tested and what is still open: [docs/THREAT-MODEL.md](docs/THREAT-MODEL.md).
