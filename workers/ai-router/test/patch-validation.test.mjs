import assert from "node:assert/strict";
import test from "node:test";
import { validateOutput } from "../src/patch-validation.mjs";

test("AI package patches cannot change release-tracking metadata", () => {
  const input = {
    pkgbase: "ferricone-bin",
    reason: "package_intake",
    files: [
      { path: "packages/ferricone-bin/PKGBUILD", content: "pkgname=ferricone-bin" },
      { path: "packages/ferricone-bin/.SRCINFO", content: "pkgbase = ferricone-bin" },
      { path: "packages/ferricone-bin/package.toml", content: 'pkgbase = "ferricone-bin"' },
    ],
  };
  const output = {
    changes: [{
      path: "packages/ferricone-bin/package.toml",
      content: 'pkgbase = "ferricone-bin"\nsource = "another-upstream"',
    }],
  };

  assert.throws(
    () => validateOutput(output, input, "account-1"),
    (error) => error.kind === "invalid_patch_path",
  );
});
