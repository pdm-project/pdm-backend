# Examples

`pdm-backend` does not build native code itself, but it can stay the PEP 517
backend while a build hook drives another build system such as Meson, CMake,
or Autotools. This page shows common integration patterns.

If Meson or CMake is the primary build system and you do not need
`pdm-backend`-specific features, dedicated backends such as `meson-python` and
`scikit-build-core` may fit better. Use the patterns below when you want
`pdm-backend` to keep handling metadata, sdists, hooks, and wheel packaging.

## Build a Python extension with Meson

Keep native sources outside the Python package directory and add them to
`source-includes` so they are packaged in the sdist but not in the wheel:

```text
.
├── meson.build
├── native/
│   └── example.cpp
├── pdm_build.py
├── pyproject.toml
└── src/
    └── mypackage/
        └── __init__.py
```

```toml
[build-system]
requires = [
    "pdm-backend",
    "meson[ninja]>=1.3",
]
build-backend = "pdm.backend"

[tool.pdm.build]
custom-hook = "pdm_build.py"
source-includes = ["meson.build", "native/"]
```

The hook builds the extension only for wheel target, marks the wheel as
platform-specific, and copies the compiled module into the package:

```python
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pdm.backend.hooks import Context

EXTENSION_NAME = "_example"


def _extension_enabled(context: Context) -> bool:
    if context.target != "wheel":
        return False
    if sys.implementation.name != "cpython":
        return False
    return os.environ.get("MYPACKAGE_PURE_PYTHON") != "1"


def pdm_build_hook_enabled(context: Context) -> bool:
    return _extension_enabled(context)


def pdm_build_initialize(context: Context) -> None:
    context.config.build_config["is-purelib"] = False


def pdm_build_update_files(context: Context, files: dict[str, Path]) -> None:
    temp_dir = Path(tempfile.mkdtemp(prefix="mypackage-meson-"))
    try:
        build_dir = temp_dir / "build"
        subprocess.run(
            [
                "meson",
                "setup",
                str(build_dir),
                "-Dbuildtype=release",
                "-Db_ndebug=if-release",
            ],
            cwd=context.root,
            check=True,
        )
        subprocess.run(
            ["meson", "compile", "-C", str(build_dir)],
            cwd=context.root,
            check=True,
        )
        candidates = [
            path
            for path in build_dir.glob(f"**/{EXTENSION_NAME}.*")
            if path.is_file() and path.suffix in {".so", ".pyd"}
        ]
        if len(candidates) != 1:
            raise RuntimeError(
                f"expected exactly one {EXTENSION_NAME} extension, found {candidates}"
            )
        destination = context.build_dir / "mypackage" / candidates[0].name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidates[0], destination)
        files[f"mypackage/{destination.name}"] = destination
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
```

`pdm_build_update_files` runs when files are collected for the artifact, so
`prepare_metadata_for_build_wheel` will not compile the extension twice.
Files placed under `context.build_dir` are collected automatically; adding the
file to `files` makes its destination path explicit.

If your `meson.build` supports the limited API, read
`context.config_settings` for `--py-limited-api` and pass the corresponding
Meson option, for example `-Dpython.allow_limited_api=true`.

## Build and ship native binaries with CMake

CMake projects often need to ship executables or shared libraries instead of a
Python extension module. Install the CMake output into the package directory
under `context.build_dir`:

```toml
[build-system]
requires = [
    "pdm-backend",
    "cmake>=3.31",
]
build-backend = "pdm.backend"

[project.scripts]
mytool = "mypackage._wrapper:main"

[tool.pdm.build]
custom-hook = "pdm_build.py"
package-dir = "src"
is-purelib = false
source-includes = [
    "CMakeLists.txt",
    "upstream/",
]
```

```python
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pdm.backend.hooks import Context


def pdm_build_hook_enabled(context: Context) -> bool:
    return context.target == "wheel"


def pdm_build_initialize(context: Context) -> None:
    # The binary is independent of the CPython ABI, but still platform-specific.
    context.builder.config_settings = {
        "--python-tag": "py3",
        "--py-limited-api": "none",
        **context.builder.config_settings,
    }


def pdm_build_update_files(context: Context, files: dict[str, Path]) -> None:
    build_tree = Path(tempfile.mkdtemp(prefix="mypackage-cmake-"))
    try:
        subprocess.run(
            [
                "cmake",
                "-S",
                str(context.root),
                "-B",
                str(build_tree),
                "-DCMAKE_BUILD_TYPE=Release",
            ],
            check=True,
        )
        subprocess.run(
            ["cmake", "--build", str(build_tree), "--config", "Release", "--parallel"],
            check=True,
        )
        subprocess.run(
            [
                "cmake",
                "--install",
                str(build_tree),
                "--config",
                "Release",
                "--prefix",
                str(context.build_dir / "mypackage"),
            ],
            check=True,
        )
    finally:
        shutil.rmtree(build_tree, ignore_errors=True)
```

Keep the CMake build tree in a temporary directory and remove it when done.
Since every file left under `context.build_dir` is collected into the
artifact, leaving the build tree there would package intermediate files as
well.

## Install files outside site-packages

Files intended for `bin`, `include`, or `share` belong in the wheel's `.data`
directory. Build them into `context.build_dir` and reference them from
`wheel-data` with `${BUILD_DIR}`:

```toml
[tool.pdm.build]
is-purelib = false

[tool.pdm.build.wheel-data]
scripts = ["${BUILD_DIR}/prefix/bin/mytool"]
```

Install the CMake or Meson output to `context.build_dir / "prefix"` so the path
above points at the packaged files. `${BUILD_DIR}` accepts glob patterns.
`relative-to` is resolved from the project root rather than `${BUILD_DIR}`,
for example `relative-to = ".pdm-build/prefix/include"` by default.

## Notes

- Use `source-includes` for files needed to build from the sdist, such as
  `meson.build`, `CMakeLists.txt`, and native source directories. These paths
  are included in the sdist and automatically excluded from wheels and
  editable builds.
- `pdm_build_initialize` also runs during `prepare_metadata_for_build_wheel`.
  Set metadata or configuration there, and keep heavy compilation in
  `pdm_build_update_files` unless it is needed to generate metadata.
- Check `context.target` or implement `pdm_build_hook_enabled` to skip
  compilation for sdist and editable builds. Editable wheels do not contain
  compiled artifacts; if you need an in-place native build for editable
  installs, build it in the source tree instead.
- `context.ensure_build_dir()` creates a `.gitignore` file inside the build
  directory. Because files under `context.build_dir` are collected into the
  artifact, create directories with `mkdir()` or add `.gitignore` to
  `excludes` if it should not appear in the wheel.
- For native Python extensions, `is-purelib = false` derives the platform and
  ABI tags from the running interpreter. Use the `--python-tag`,
  `--py-limited-api`, and `--plat-name` config settings to override them,
  either in `pyproject.toml` or from the build hook.
