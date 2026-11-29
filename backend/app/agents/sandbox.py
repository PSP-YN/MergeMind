import asyncio
import os
import shutil
import tempfile
from uuid import uuid4
from pathlib import Path

from backend.app.agents.patch_safety import validate_unified_diff
from backend.app.agents.repository import parse_repository_url
from backend.app.core.config import settings


EXCLUDED_TEST_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".tox", ".mypy_cache", ".pytest_cache", "site-packages",
}


async def _run(args: list[str], *, cwd: str | None = None, env: dict | None = None,
               timeout: int = 90, cleanup_container: str | None = None) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.communicate()
        if cleanup_container:
            try:
                cleanup = await asyncio.create_subprocess_exec(
                    "docker", "rm", "-f", cleanup_container,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await asyncio.wait_for(cleanup.communicate(), timeout=10)
            except Exception:
                pass
        return 124, f"Command timed out after {timeout} seconds: {args[0]}"
    return process.returncode or 0, output.decode("utf-8", errors="replace")[-8000:]


def _has_python_tests(root: Path) -> bool:
    """Find Python test files without traversing virtualenvs or vendored trees."""
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in EXCLUDED_TEST_DIRS]
        if any((name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")
               for name in files):
            return True
    return False


def _container_security_args(checkout: Path) -> list[str]:
    """Restrictive Docker runtime profile for untrusted repository code."""
    return [
        "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=64",
        "--memory=768m", "--memory-swap=768m", "--cpus=1", "--ulimit", "nofile=256:256",
        "--user=65534:65534",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=128m",
        "-e", "HOME=/tmp", "-e", "TMPDIR=/tmp",
        "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "PYTHONPYCACHEPREFIX=/tmp/mergemind-pycache",
        "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
        "-v", f"{checkout}:/workspace:ro", "-w", "/workspace",
    ]


async def _image_exists(docker: str, image: str) -> bool:
    code, _ = await _run([docker, "image", "inspect", image], timeout=10)
    return code == 0


async def verify_patch_in_sandbox(repository_url: str, patch: str) -> str:
    """Validate a diff in a disposable clone and run supported Python tests.

    Repository code is executed only inside a no-network, read-only Docker container.
    The target repository is never modified. Project dependencies are not installed.
    """
    try:
        patch = validate_unified_diff(patch)
    except ValueError as exc:
        return f"FAILED — patch validation: {exc}"
    if patch == "NO_PATCH":
        return "SKIPPED — Implementer did not produce a patch."
    if not shutil.which("git"):
        return "PARTIAL — Git is not installed. Patch application and sandbox checks were not run."

    try:
        owner, repo = parse_repository_url(repository_url)
    except Exception as exc:
        return f"FAILED — repository URL validation: {exc}"

    with tempfile.TemporaryDirectory(prefix="mergemind-review-") as temp:
        root = Path(temp)
        checkout = root / "source"
        safe_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }
        clone_code, clone_output = await _run(
            ["git", "clone", "--depth", "1", "--no-recurse-submodules",
             f"https://github.com/{owner}/{repo}.git", str(checkout)],
            env=safe_env, timeout=120,
        )
        if clone_code != 0:
            return ("FAILED — could not create disposable public repository checkout. "
                    f"{clone_output[-1500:]}")

        patch_file = root / "proposal.patch"
        patch_file.write_text(patch.rstrip("\n") + "\n", encoding="utf-8")
        check_code, check_output = await _run(
            ["git", "apply", "--check", str(patch_file)],
            cwd=str(checkout), env=safe_env, timeout=20,
        )
        if check_code != 0:
            return ("FAILED — proposed diff does not apply cleanly to the repository. "
                    f"{check_output[-1500:]}")
        apply_code, apply_output = await _run(
            ["git", "apply", str(patch_file)],
            cwd=str(checkout), env=safe_env, timeout=20,
        )
        if apply_code != 0:
            return ("FAILED — could not apply the proposal to the disposable checkout. "
                    f"{apply_output[-1500:]}")
        diff_code, diff_output = await _run(
            ["git", "diff", "--check"], cwd=str(checkout), env=safe_env, timeout=20,
        )
        if diff_code != 0:
            return ("FAILED — git diff --check found whitespace or patch-format problems. "
                    f"{diff_output[-1500:]}")

        result = [
            "Patch application: PASS (disposable clone only)",
            "git diff --check: PASS",
        ]
        docker = shutil.which("docker")
        if not docker:
            result.append("Python syntax check: SKIPPED (Docker is not installed)")
            result.append("Project tests: NOT RUN (untrusted code is never executed on the host)")
            return "\n".join(result)

        test_image = settings.sandbox_test_image
        if not await _image_exists(docker, test_image):
            result.append(
                f"Python syntax check: SKIPPED (sandbox test image '{test_image}' is not installed; "
                "build it with scripts/build-sandbox-image.sh)"
            )
            result.append("Project tests: SKIPPED (sandbox test image unavailable)")
            return "\n".join(result)

        security_args = _container_security_args(checkout)
        syntax_container = f"mergemind-syntax-{uuid4().hex[:12]}"
        syntax_code, syntax_output = await _run(
            [docker, "run", "--name", syntax_container, *security_args,
             test_image, "python", "-m", "compileall", "-q", "."],
            timeout=90,
            cleanup_container=syntax_container,
        )
        if syntax_code == 0:
            result.append("Python syntax check: PASS (read-only, no-network Docker container)")
        else:
            result.append(f"Python syntax check: FAIL (exit {syntax_code}) {syntax_output[-1500:]}")
            result.append("Project tests: NOT RUN (syntax validation failed)")
            return "\n".join(result)

        if not _has_python_tests(checkout):
            result.append("Project tests: SKIPPED (no Python test files detected)")
            result.append("Target repository dependencies: NOT INSTALLED (arbitrary dependency installation is intentionally disabled)")
            return "\n".join(result)

        test_container = f"mergemind-tests-{uuid4().hex[:12]}"
        test_code, test_output = await _run(
            [docker, "run", "--name", test_container, *security_args,
             "-e", "MERGEMIND_DATABASE_PATH=/tmp/mergemind-tests.sqlite3",
             test_image, "python", "-m", "pytest",
             "-q", "--tb=short", "--disable-warnings", "--maxfail=1", "-p", "no:cacheprovider"],
            timeout=settings.sandbox_test_timeout_seconds,
            cleanup_container=test_container,
        )
        if test_code == 0:
            result.append("Project tests: PASS (pytest executed inside the isolated container)")
        elif test_code == 124:
            result.append("Project tests: TIMEOUT (sandbox execution limit reached)")
        elif "ModuleNotFoundError" in test_output or "No module named" in test_output:
            result.append("Project tests: BLOCKED (a required project dependency is not present in the isolated image)")
        else:
            result.append(f"Project tests: FAIL (exit {test_code})")
        result.append("Project test output:")
        result.append(test_output or "(no test output)")
        result.append("Target repository dependencies: NOT INSTALLED (arbitrary dependency installation is intentionally disabled)")
        return "\n".join(result)
