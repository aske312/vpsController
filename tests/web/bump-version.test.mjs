import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { bumpVersion } from "../../scripts/bump-version.mjs";

const paths = ["package.json", "package-lock.json", "scripts/runtime/package.json", "scripts/runtime/package-lock.json"];
function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), "version-bump-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, "scripts/runtime"), { recursive: true });
  for (const path of paths) writeFileSync(join(root, path), readFileSync(new URL("../../" + path, import.meta.url)));
  const read = path => JSON.parse(readFileSync(join(root, path), "utf8"));
  return { root, read };
}

test("version bump advances all manifests without changing locked dependencies", t => {
  const { root, read } = fixture(t);
  const initial = read("package.json").version;
  const [major, minor, patch] = initial.split(".").map(Number);
  const dependencies = paths.filter(p => p.endsWith("lock.json")).map(path => {
    const packages = read(path).packages; delete packages[""]; return packages;
  });
  for (const [change, expected] of [["patch", `${major}.${minor}.${patch + 1}`], ["minor", `${major}.${minor + 1}.0`], ["major", `${major + 1}.0.0`]]) {
    assert.equal(bumpVersion(root, change), expected);
    for (const path of paths) {
      assert.equal(read(path).version, expected);
      if (path.endsWith("lock.json")) assert.equal(read(path).packages[""].version, expected);
    }
  }
  paths.filter(p => p.endsWith("lock.json")).forEach((path, i) => {
    const packages = read(path).packages; delete packages[""]; assert.deepEqual(packages, dependencies[i]);
  });
});

test("invalid versions and inconsistent manifests fail before any file is written", t => {
  const { root, read } = fixture(t);
  for (const change of [read("package.json").version, "0.0.0", "5.0.0-rc.1", "05.0.0", undefined]) {
    const before = paths.map(p => readFileSync(join(root, p), "utf8"));
    assert.throws(() => bumpVersion(root, change));
    assert.deepEqual(paths.map(p => readFileSync(join(root, p), "utf8")), before);
  }
  const broken = read("scripts/runtime/package.json"); broken.version = "0.0.1";
  writeFileSync(join(root, "scripts/runtime/package.json"), JSON.stringify(broken));
  const before = paths.map(p => readFileSync(join(root, p), "utf8"));
  assert.throws(() => bumpVersion(root, "minor"), /inconsistent/);
  assert.deepEqual(paths.map(p => readFileSync(join(root, p), "utf8")), before);
});
