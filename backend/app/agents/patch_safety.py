import re


class UnsafePatch(ValueError):
    pass


_MAX_PATCH_BYTES = 500_000
_DIFF_HEADER = re.compile(r"^diff --git a/(.+) b/(.+)$", re.MULTILINE)
_FILE_HEADER = re.compile(r"^(?:---|\+\+\+) ([ab]/[^\s]+|/dev/null)(?:\t.*)?$", re.MULTILINE)


def _validate_path(path: str) -> None:
    if path == "/dev/null":
        return
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        raise UnsafePatch("Patch contains an absolute or invalid file path")
    normalized = path[2:] if path.startswith(("a/", "b/")) else path
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise UnsafePatch("Patch contains an unsafe file path")
    if ".git" in parts:
        raise UnsafePatch("Patch may not modify Git metadata")


def validate_unified_diff(patch: str) -> str:
    patch = patch.strip()
    fence = chr(96) * 3
    if patch.startswith(fence) and patch.endswith(fence):
        lines = patch.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == fence:
            patch = "\n".join(lines[1:-1]).strip()
    if patch == "NO_PATCH":
        return patch
    if not patch:
        raise UnsafePatch("Model output is empty")
    if len(patch.encode("utf-8")) > _MAX_PATCH_BYTES:
        raise UnsafePatch("Proposed patch exceeds 500 KB")
    if "\x00" in patch:
        raise UnsafePatch("Patch contains a null byte")
    if "GIT binary patch" in patch or patch.startswith("Binary files "):
        raise UnsafePatch("Binary patches are not supported")
    if not patch.startswith("diff --git ") and not patch.startswith("--- a/"):
        raise UnsafePatch("Model output is not a unified diff")

    diff_headers = _DIFF_HEADER.findall(patch)
    file_headers = _FILE_HEADER.findall(patch)
    if not file_headers or len(file_headers) % 2:
        raise UnsafePatch("Unified diff must contain paired --- and +++ file headers")
    if not re.search(r"^@@(?:@)? ", patch, flags=re.MULTILINE):
        raise UnsafePatch("Unified diff must contain at least one hunk")

    for old_path, new_path in diff_headers:
        _validate_path(old_path)
        _validate_path(new_path)
    for path in file_headers:
        _validate_path(path)

    if diff_headers and len(diff_headers) * 2 != len(file_headers):
        raise UnsafePatch("Diff file headers do not match the declared changed files")
    return patch
