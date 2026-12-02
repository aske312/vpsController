import { readFileSync, writeFileSync, renameSync } from "node:fs";
import { pathToFileURL, fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { runtimeManifest } from "./runtime-manifest.mjs";

// Usage: node scripts/bump-version.mjs patch|minor|major|X.Y.Z, then commit.
// package.json keeps the stable application version for both channels.
// The release planner adds rc.N metadata on test-pro and reuses identical trees.
// After production publication, new code requires an explicit version bump.
const stable = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;

export function bumpVersion(root, change) {
  const read = path => JSON.parse(readFileSync(resolve(root, path), "utf8"));
  const source = read("package.json");
  if (!stable.test(source.version)) throw new Error("Application version must be stable X.Y.Z");
  const old = source.version;
  let version = change;
  if (["major", "minor", "patch"].includes(change)) {
    const parts = old.split(".").map(Number), index = ["major", "minor", "patch"].indexOf(change);
    parts[index]++;
    for (let i = index + 1; i < 3; i++) parts[i] = 0;
    version = parts.join(".");
  }
  if (!stable.test(version)) throw new Error("Use patch, minor, major or an explicit stable X.Y.Z");
  const before = old.split(".").map(Number), after = version.split(".").map(Number);
  const difference = after.findIndex((part, index) => part !== before[index]);
  if (difference < 0 || after[difference] < before[difference]) throw new Error("The new version must be greater than the current version");
  const lock = read("package-lock.json"), runtimeLock = read("scripts/runtime/package-lock.json");
  if ([lock.version, lock.packages?.[""]?.version, runtimeLock.version, runtimeLock.packages?.[""]?.version,
    read("scripts/runtime/package.json").version].some(value => value !== old)) throw new Error("Version manifests are inconsistent; repair them before bumping");
  source.version = version;
  for (const item of [lock, runtimeLock]) { item.version = version; item.packages[""].version = version; }
  const documents = {"package.json": source, "package-lock.json": lock,
    "scripts/runtime/package.json": runtimeManifest(source), "scripts/runtime/package-lock.json": runtimeLock};
  for (const [path, value] of Object.entries(documents)) writeFileSync(resolve(root, path + ".version-tmp"), JSON.stringify(value, null, 2) + "\n");
  for (const path of Object.keys(documents)) renameSync(resolve(root, path + ".version-tmp"), resolve(root, path));
  return version;
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  console.log(bumpVersion(resolve(fileURLToPath(new URL("..", import.meta.url))), process.argv[2]));
}
