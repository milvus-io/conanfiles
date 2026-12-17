#!/usr/bin/env python3
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

BASE_SHA = os.environ.get("BASE_SHA")
PR_NUMBER = os.environ.get("PR_NUMBER")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY")
GH_TOKEN = os.environ.get("GH_TOKEN")
TARGETS_FILE = Path(os.environ["TARGETS_FILE"])
HEAD_REF = "HEAD"

if not BASE_SHA and not PR_NUMBER:
    raise SystemExit("Either BASE_SHA or PR_NUMBER must be provided")

if PR_NUMBER and not GITHUB_REPOSITORY:
    raise SystemExit("GITHUB_REPOSITORY must be provided when PR_NUMBER is set")

if PR_NUMBER and not GH_TOKEN:
    raise SystemExit("GH_TOKEN must be provided when PR_NUMBER is set")

if PR_NUMBER and not BASE_SHA:
    raise SystemExit("BASE_SHA is still required when PR_NUMBER is set so old file contents can be compared")

if PR_NUMBER and not re.fullmatch(r"[0-9]+", PR_NUMBER):
    raise SystemExit(f"Invalid PR_NUMBER: {PR_NUMBER!r}")

if GITHUB_REPOSITORY and not re.fullmatch(r"[^/]+/[^/]+", GITHUB_REPOSITORY):
    raise SystemExit(f"Invalid GITHUB_REPOSITORY: {GITHUB_REPOSITORY!r}")


def git_stdout(args):
    return subprocess.run(
        ["git", *args],
        check=True,
        text=True,
        capture_output=True,
    ).stdout


def git_lines(args):
    return git_stdout(args).splitlines()


def github_pr_files():
    result = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{GITHUB_REPOSITORY}/pulls/{PR_NUMBER}/files",
            "--paginate",
            "--jq",
            ".[] | select(.status != \"removed\") | .filename",
        ],
        check=True,
        text=True,
        capture_output=True,
        env={**os.environ, "GH_TOKEN": GH_TOKEN},
    )
    return [line for line in result.stdout.splitlines() if line]


CHANGED_FILES = github_pr_files() if PR_NUMBER else None


def changed_files_matching(prefix):
    if CHANGED_FILES is None:
        return None
    return [path for path in CHANGED_FILES if path.startswith(prefix)]


def changed_config_files():
    if CHANGED_FILES is None:
        return None
    return [
        path for path in CHANGED_FILES
        if path.startswith("recipes/") and path.endswith("/config.yml")
    ]


def load_yaml(path):
    path = Path(path)
    if not path.is_file():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def load_yaml_at(ref, path):
    result = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        text=True,
        capture_output=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return {}
    return yaml.safe_load(result.stdout) or {}


def maybe_load_yaml_at_head(path):
    if CHANGED_FILES is None:
        return load_yaml(path)
    return load_yaml_at(HEAD_REF, path)


def version_folder(info):
    return info.get("folder", "all") if isinstance(info, dict) else "all"


def version_sort_key(version):
    normalized = str(version).lower()
    if normalized.startswith("v"):
        normalized = normalized[1:]
    tokens = []
    for token in re.findall(r"\d+|[a-z]+|[^0-9a-z]+", normalized):
        if token.isdigit():
            tokens.append((2, int(token)))
        elif token.isalpha():
            tokens.append((1, token))
        else:
            tokens.append((0, token))
    return tuple(tokens), str(version)


def pr_number_reason(path):
    if PR_NUMBER:
        return f"changed in PR #{PR_NUMBER}: {path}"
    return f"changed {path}"


REMOTE = "default-conan-local2"


def _conan_list_json(pattern):
    if not shutil.which("conan"):
        return None
    try:
        result = subprocess.run(
            ["conan", "list", pattern, "-r", REMOTE, "--format=json"],
            text=True,
            capture_output=True,
            timeout=120,
        )
        if result.returncode != 0:
            return None
        return json.loads(result.stdout or "{}")
    except Exception:
        return None


def remote_versions(package):
    """Return dict {version: {'@milvus/dev': bool, 'no_channel': bool}} published on the remote.

    Only versions present in the package's config.yml are considered, so stale
    or conancenter-derived refs do not drive the channel decision.
    """
    out = {}
    data = _conan_list_json(f"{package}/*")
    if not data:
        return out
    for ref, info in (data.get(REMOTE) or {}).items():
        if ref == "error" or not isinstance(info, dict):
            continue
        if ref.startswith(f"{package}/"):
            version = ref[len(package) + 1:]
            if "@" in version:
                version, channel = version.split("@", 1)
                if channel != "milvus/dev":
                    continue
            if version not in versions_for(package):
                # skip versions not in config.yml (e.g. conancenter-derived)
                continue
            entry = out.setdefault(version, {"@milvus/dev": False, "no_channel": False})
            if channel == "milvus/dev":
                entry["@milvus/dev"] = True
            else:
                entry["no_channel"] = True
    return out


def _latest_timestamp(package, version, channel):
    """Latest revision timestamp for a published pkg/version (optionally @user/channel)."""
    if channel:
        pattern = f"{package}/{version}@{channel}#*"
    else:
        pattern = f"{package}/{version}#*"
    data = _conan_list_json(pattern)
    if not data:
        return None
    for ref, info in (data.get(REMOTE) or {}).items():
        if ref == "error" or not isinstance(info, dict):
            continue
        revisions = info.get("revisions") or {}
        stamps = [r.get("timestamp") for r in revisions.values() if r.get("timestamp")]
        if stamps:
            return max(stamps)
    return None


def _remote_revisions(package, version, channel):
    """Set of revision hashes published on the remote for pkg/version (optionally @user/channel)."""
    if channel:
        pattern = f"{package}/{version}@{channel}#*"
    else:
        pattern = f"{package}/{version}#*"
    data = _conan_list_json(pattern)
    if not data:
        return set()
    for ref, info in (data.get(REMOTE) or {}).items():
        if ref == "error" or not isinstance(info, dict):
            continue
        revisions = info.get("revisions") or {}
        return set(revisions.keys())
    return set()


def current_recipe_rev(package, version, conanfile):
    """Export the current recipe locally and return its recipe revision (RREV)."""
    if not shutil.which("conan"):
        return None
    recipe = Path("recipes", package, conanfile)
    if not recipe.is_file():
        return None
    try:
        result = subprocess.run(
            ["conan", "export", str(recipe), f"--name={package}", f"--version={version}"],
            text=True,
            capture_output=True,
            timeout=120,
        )
        match = re.search(
            rf"{re.escape(package)}/{re.escape(version)}#([0-9a-f]{{32}})",
            result.stdout + result.stderr,
        )
        return match.group(1) if match else None
    except Exception:
        return None


def remote_channel_for_version(package, version, conanfile=None, allow_highest_fallback=True):
    """Decide the channel to publish for a given package/version.

    Strategy, in order:
    1. If the current recipe revision (RREV) matches the no-channel variant on
       the remote, use no-channel. RREV is channel-independent, so when the same
       content was published both ways (post-#319 m4 case) we prefer no-channel
       to avoid re-creating the channel-variant conflict.
    2. Else if the RREV matches the @milvus/dev variant, use @milvus/dev.
    3. Else compare upload timestamps of the two variants (newer wins); when
       only one variant exists, mirror it.
    4. If neither variant has a timestamp, fall back to the package's highest
       published (config-yml-filtered) version's channel, with a bounded
       recursion (no further fallback).
    """
    rev = current_recipe_rev(package, version, conanfile) if conanfile else None
    if rev:
        has_milvus = rev in _remote_revisions(package, version, "milvus/dev")
        has_nochan = rev in _remote_revisions(package, version, "")
        if has_nochan:
            return ""
        if has_milvus:
            return "milvus/dev"
    t_milvus = _latest_timestamp(package, version, "milvus/dev")
    t_nochan = _latest_timestamp(package, version, "")
    if t_milvus is None and t_nochan is None:
        if allow_highest_fallback:
            return remote_channel_for_highest(package)
        return "milvus/dev"
    if t_milvus is None:
        return ""
    if t_nochan is None:
        return "milvus/dev"
    return "milvus/dev" if t_milvus >= t_nochan else ""


def remote_channel_for_highest(package):
    """Decide the channel to publish for a conanfile.py (folder) change by
    checking the highest version of the package already published on the remote
    (filtered to versions present in config.yml). The recursion into
    remote_channel_for_version is bounded: it disables the highest-fallback, so
    a highest version that has neither a no-channel nor an @milvus/dev revision
    yields 'milvus/dev' instead of recursing forever.
    """
    versions = remote_versions(package)
    if not versions:
        return "milvus/dev"
    highest = max(versions.keys(), key=version_sort_key)
    return remote_channel_for_version(package, highest, allow_highest_fallback=False)


def get_changed_configs():
    configs = changed_config_files()
    if configs is not None:
        return configs
    return git_lines(["diff", "--diff-filter=ACMR", "--name-only", BASE_SHA, HEAD_REF, "--", "recipes/*/config.yml"])


def get_changed_recipe_files():
    files = changed_files_matching("recipes/")
    if files is not None:
        return files
    return git_lines(["diff", "--diff-filter=ACMR", "--name-only", BASE_SHA, HEAD_REF, "--", "recipes"])


config_cache = {}
VARIANT_NAME = r"[a-z0-9][a-z0-9_.+-]*"


def config_for(package):
    if package not in config_cache:
        path = Path("recipes", package, "config.yml")
        config = load_yaml(path)
        for folder, info in (config.get("variants") or {}).items():
            if not isinstance(folder, str) or not re.fullmatch(VARIANT_NAME, folder) or not isinstance(info, dict):
                raise SystemExit(f"{path}: invalid variant {folder!r}")
            # Ordinary recipe folders are exported both unqualified and under @milvus/dev.
            if any(version_folder(v) == folder for v in (config.get("versions") or {}).values()):
                raise SystemExit(f"{path}: variant {folder!r} needs a separate folder")
            channel = info.get("user_channel")
            if (
                not isinstance(channel, str)
                or not re.fullmatch(f"{VARIANT_NAME}/{VARIANT_NAME}", channel)
                or channel == "milvus/dev"
            ):
                raise SystemExit(f"{path}: invalid variant user_channel {channel!r}")
        config_cache[package] = config
    return config_cache[package]


def versions_for(package):
    return config_for(package).get("versions") or {}


def variants_for(package):
    return config_for(package).get("variants") or {}


targets = []
target_keys = set()
covered_folders = set()


def add_target(package, version, reason, channel_mode="version", *, variant=None):
    versions = versions_for(package)
    info = versions.get(version)
    if info is None:
        raise SystemExit(f"recipes/{package}/config.yml: version {version!r} is not present in the final config.yml")

    folder = variant if variant is not None else version_folder(info)
    conanfile = f"{folder}/conanfile.py"
    if not Path("recipes", package, conanfile).is_file():
        raise SystemExit(f"recipes/{package}/{conanfile} does not exist")

    key = (package, version, conanfile)
    if key in target_keys:
        return

    if variant is not None:
        channel = variants_for(package)[variant]["user_channel"]
    elif channel_mode == "highest":
        channel = remote_channel_for_highest(package)
    else:
        channel = remote_channel_for_version(package, version, conanfile)

    target_keys.add(key)
    covered_folders.add((package, folder))
    targets.append((package, version, conanfile, channel))
    print(f"Selected {package}/{version} ({conanfile}): {reason} -> channel={channel or '(no channel)'}")


def pick_version_for_folder(package, folder):
    candidates = [
        version
        for version, info in versions_for(package).items()
        if version_folder(info) == folder
    ]
    if candidates:
        return max(candidates, key=version_sort_key)
    raise SystemExit(f"recipes/{package}/{folder} changed, but no version in recipes/{package}/config.yml uses that folder")


def changed_conandata_versions(path):
    old = load_yaml_at(BASE_SHA, path)
    new = maybe_load_yaml_at_head(path)
    changed = set()
    for section in ("sources", "patches"):
        old_values = old.get(section) or {}
        new_values = new.get(section) or {}
        if not isinstance(old_values, dict) or not isinstance(new_values, dict):
            continue
        for version, value in new_values.items():
            if old_values.get(version) != value:
                changed.add(version)
    return changed


def detect_config_changes(changed_configs):
    for config_path in changed_configs:
        path = Path(config_path)
        parts = path.parts
        if len(parts) != 3 or parts[0] != "recipes" or parts[2] != "config.yml":
            continue

        package = parts[1]
        old_config = load_yaml_at(BASE_SHA, config_path)
        old_versions = old_config.get("versions") or {}
        new_versions = versions_for(package)
        old_variants = old_config.get("variants") or {}
        for folder, info in variants_for(package).items():
            if folder not in old_variants or old_variants[folder] != info:
                add_target(package, info.get("version"), "changed variant in config.yml", variant=folder)

        for version in sorted(new_versions.keys() - old_versions.keys(), key=version_sort_key):
            add_target(package, version, "new version in config.yml", channel_mode="version")

        for version, info in sorted(new_versions.items(), key=lambda item: version_sort_key(item[0])):
            if version in old_versions and old_versions[version] != info:
                add_target(package, version, "changed version mapping in config.yml", channel_mode="version")


def detect_recipe_file_changes(changed_recipe_files):
    affected_folders = []
    seen_affected_folders = set()

    for changed_path in changed_recipe_files:
        path = Path(changed_path)
        parts = path.parts
        if len(parts) < 4 or parts[0] != "recipes":
            continue

        package = parts[1]
        folder = parts[2]
        folder_key = (package, folder)

        if path.name == "config.yml":
            continue

        # A variant's conandata may list the same version as the ordinary recipe.
        variant = variants_for(package).get(folder)
        if variant is not None:
            add_target(package, variant.get("version"), pr_number_reason(changed_path), variant=folder)
            continue

        if path.name == "conandata.yml":
            for version in sorted(changed_conandata_versions(changed_path), key=version_sort_key):
                if version in versions_for(package):
                    add_target(package, version, pr_number_reason(changed_path), channel_mode="version")
            continue

        if folder_key not in seen_affected_folders:
            seen_affected_folders.add(folder_key)
            affected_folders.append((package, folder, changed_path))

    for package, folder, changed_path in affected_folders:
        if (package, folder) in covered_folders:
            continue
        version = pick_version_for_folder(package, folder)
        add_target(package, version, pr_number_reason(changed_path), channel_mode="highest")


def write_outputs():
    with TARGETS_FILE.open("w") as out:
        for target in targets:
            out.write("\t".join(target) + "\n")

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a") as out:
            print(f"count={len(targets)}", file=out)

    if targets:
        print("Detected recipe versions to build:")
        for package, version, conanfile, channel in targets:
            suffix = f"@{channel}" if channel else ""
            print(f"  - {package}/{version}{suffix} ({conanfile})")
    else:
        print("No recipe versions were selected for this PR.")


def main():
    changed_configs = get_changed_configs()
    changed_recipe_files = get_changed_recipe_files()
    print_source = f"PR #{PR_NUMBER}" if PR_NUMBER else f"git diff {BASE_SHA}..{HEAD_REF}"
    print(f"detection_source: {print_source}")
    print("changed_configs:", changed_configs)
    print("changed_recipe_files:", changed_recipe_files)

    detect_config_changes(changed_configs)
    detect_recipe_file_changes(changed_recipe_files)
    write_outputs()


if __name__ == "__main__":
    main()
