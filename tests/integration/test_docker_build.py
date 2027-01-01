"""Docker build and runtime integration tests.

Verifies the acceptance criteria for issue #252:
- `just docker-build` produces a running image
- `docker run -p 8080:8080 pdomain-ocr-labeler-spa` serves SPA at `/`
- `/healthz` returns 200 from the container
- Image does not include build tools or node_modules in the runtime stage
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
JUSTFILE = REPO_ROOT / "justfile"
DOCKER_IMAGE = "pdomain-ocr-labeler-spa:dev"


def _have_docker() -> bool:
    """Check if docker is available."""
    return shutil.which("docker") is not None


def _have_just() -> bool:
    """Check if just is available."""
    return shutil.which("just") is not None


def _have_pnpm() -> bool:
    """Check if pnpm is available (needed for just docker-build → frontend-build)."""
    return shutil.which("pnpm") is not None


def _run_just_docker_build() -> None:
    """Run `just docker-build` to build the image."""
    result = subprocess.run(
        ["just", "--justfile", str(JUSTFILE), "docker-build"],
        capture_output=True,
        text=True,
        timeout=600,  # 10 minutes for docker build
    )
    assert result.returncode == 0, (
        f"`just docker-build` failed (rc={result.returncode}):\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def _image_exists(image: str) -> bool:
    """Check if a Docker image exists."""
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.returncode == 0


def _get_image_history(image: str) -> str:
    """Get the history of a Docker image (for layer inspection)."""
    result = subprocess.run(
        ["docker", "image", "history", image],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, f"Failed to get image history: {result.stderr}"
    return result.stdout


def _run_container_and_check_healthz(image: str, port: int = 8080, timeout: int = 30) -> bool:
    """Run container and check /healthz returns 200; cleans up after."""
    container_id = None
    try:
        # Start the container in detached mode
        result = subprocess.run(
            ["docker", "run", "-d", "-p", f"{port}:8080", image],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, f"Failed to start container: {result.stderr}"
        container_id = result.stdout.strip()

        # Let curl retry connection-refused/transient failures up to timeout without sleep loops.
        health_result = subprocess.run(
            [
                "curl",
                "-f",
                "-s",
                "--retry",
                str(timeout),
                "--retry-delay",
                "1",
                "--retry-max-time",
                str(timeout),
                "--retry-all-errors",
                f"http://localhost:{port}/healthz",
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 5,
        )
        return health_result.returncode == 0
    finally:
        # Clean up the container
        if container_id:
            subprocess.run(
                ["docker", "rm", "-f", container_id],
                capture_output=True,
                timeout=10,
            )


def _check_spa_served(port: int = 8080, timeout: int = 30) -> bool:
    """Check if the SPA is served at / (should contain index.html content)."""
    result = subprocess.run(
        [
            "curl",
            "-f",
            "-s",
            "--retry",
            str(timeout),
            "--retry-delay",
            "1",
            "--retry-max-time",
            str(timeout),
            "--retry-all-errors",
            f"http://localhost:{port}/",
        ],
        capture_output=True,
        text=True,
        timeout=timeout + 5,
    )
    if result.returncode != 0:
        return False
    # Check if response looks like an HTML page (contains html/body tags)
    return "<html" in result.stdout.lower() or "<body" in result.stdout.lower()


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(not _have_just(), reason="`just` not on PATH")
@pytest.mark.skipif(not _have_docker(), reason="docker not on PATH")
@pytest.mark.skipif(not _have_pnpm(), reason="pnpm not on PATH (needed by just docker-build)")
class TestDockerBuild:
    """Tests for `just docker-build` producing a running image."""

    @pytest.fixture(scope="class")
    def built_image(self) -> str:
        """Build the Docker image once for the class instead of once per test."""
        _run_just_docker_build()
        return DOCKER_IMAGE

    def test_make_docker_build_produces_running_image(self, built_image: str) -> None:
        """Verify `just docker-build` produces a running image."""
        assert _image_exists(built_image), f"Image {built_image} not found after build"

    def test_docker_run_serves_spa_at_root(self, built_image: str) -> None:
        """Verify `docker run -p 8080:8080 pdomain-ocr-labeler-spa` serves SPA at `/`."""
        # Start container and verify SPA is served
        container_id = None
        try:
            result = subprocess.run(
                ["docker", "run", "-d", "-p", "8080:8080", built_image],
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert result.returncode == 0, f"Failed to start container: {result.stderr}"
            container_id = result.stdout.strip()

            assert _check_spa_served(8080, timeout=30), "SPA not served at / from container"
        finally:
            if container_id:
                subprocess.run(
                    ["docker", "rm", "-f", container_id],
                    capture_output=True,
                    timeout=10,
                )

    def test_healthz_returns_200(self, built_image: str) -> None:
        """Verify `/healthz` returns 200 from the container."""
        healthz_ok = _run_container_and_check_healthz(built_image, port=8080, timeout=30)
        assert healthz_ok, "Container /healthz endpoint not returning 200"

    def test_runtime_image_excludes_build_tools_and_node_modules(self, built_image: str) -> None:
        """Verify image does not include build tools or node_modules in the runtime stage."""
        # The runtime stage should not have layers from the spa stage
        # (spa stage is node:24, runtime stage is python:3.13-slim)
        # We can verify by checking that there's no `npm` or `node_modules` in the final image

        # Verify by inspecting the image for the absence of certain files
        # Create a temporary container and check if node_modules exists
        result = subprocess.run(
            ["docker", "run", "--rm", built_image, "ls", "-la", "/app/node_modules"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        # Should fail because node_modules should not exist in runtime
        assert result.returncode != 0, (
            "node_modules found in runtime image — runtime stage should not include SPA build artifacts"
        )

        # Also check that npm/node tools aren't in the runtime
        result = subprocess.run(
            ["docker", "run", "--rm", DOCKER_IMAGE, "which", "npm"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode != 0, "npm found in runtime image — build tools should be excluded"

        # Verify git is not in the final runtime (B-21)
        result = subprocess.run(
            ["docker", "run", "--rm", DOCKER_IMAGE, "which", "git"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode != 0, (
            "git found in runtime image — B-21 requires git be purged from final layer"
        )
