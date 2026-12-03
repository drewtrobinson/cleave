# Code signing policy

Free code signing provided by [SignPath.io](https://signpath.io), certificate by
[SignPath Foundation](https://signpath.org).

> **Status:** Cleave has applied to the SignPath Foundation open-source program.
> Until it is accepted, releases are not signed and Windows may show a
> SmartScreen warning ("Windows protected your PC" → More info → Run anyway).
> Signed releases will say so in their release notes.

## What is signed

From each release, built by the [Build Cleave.exe](.github/workflows/build-windows.yml)
workflow on GitHub Actions from a `v*` tag of this repository:

- `Cleave.exe` (the program, in both downloads)
- `Cleave-setup.exe` (the installer)

Nothing is signed that wasn't built by that workflow from this repository's
source. Third-party components bundled into the program (Python and the
open-source libraries listed in the README) are not represented as Cleave's
own code. The browser extension is distributed as source and is not signed.

## Team roles

Cleave is maintained by one person, who holds all roles:

| Role | Members |
| --- | --- |
| Committers and reviewers | [@drewtrobinson](https://github.com/drewtrobinson) |
| Approvers | [@drewtrobinson](https://github.com/drewtrobinson) |

Changes from anyone else arrive as pull requests and are reviewed before they
are merged. Every signing request is approved by hand in SignPath. All team
members use multi-factor authentication on GitHub and SignPath.

## Privacy

Cleave doesn't send data to any networked system unless you ask it to, with
one exception: it checks GitHub for new versions of itself, which you can turn
off. Details are in [PRIVACY.txt](PRIVACY.txt), which the installer also shows
before installing.

## Reporting a problem

If you think a signed Cleave file is malicious or wasn't built from this
repository, open an issue at
<https://github.com/drewtrobinson/cleave/issues> or contact SignPath
Foundation at <https://signpath.org>.
