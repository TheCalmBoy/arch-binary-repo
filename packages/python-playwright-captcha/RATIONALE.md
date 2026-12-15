# Why this recipe looks like this

_Written automatically after each AI patch and automatic repair; newest first. Do not edit by hand._

## 2026-12-15 — automatic repair (makedepends: python-setuptools)

**Intent.** The build failed and the log matched a documented signature, so the recipe was edited: python-build runs with --no-isolation, so the setuptools backend must be installed; the recipe omits it from makedepends.

**Decisions.**
- makedepends now includes python-setuptools — python-build runs with --no-isolation, so the setuptools backend must be installed; the recipe omits it from makedepends _(evidence: the failed build log of this package)_

**Considered and rejected.**
- stop and wait for a human — the signature is documented and the edit is mechanical
