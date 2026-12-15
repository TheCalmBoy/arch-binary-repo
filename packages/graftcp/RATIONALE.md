# Why this recipe looks like this

_Written automatically after each AI patch and automatic repair; newest first. Do not edit by hand._

## 2026-12-15 — automatic repair (option: !lto)

**Intent.** The build failed and the log matched a documented signature, so the recipe was edited: the toolchain cannot link objects built with LTO (Go cgo rejects .gnu.debuglto_ sections); this package must build without LTO.

**Decisions.**
- options now includes !lto — the toolchain cannot link objects built with LTO (Go cgo rejects .gnu.debuglto_ sections); this package must build without LTO _(evidence: the failed build log of this package)_

**Considered and rejected.**
- stop and wait for a human — the signature is documented and the edit is mechanical
