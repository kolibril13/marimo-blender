import importlib.machinery
import importlib.metadata
import importlib.util
import inspect
import logging
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import traceback
from typing import Any, Callable


def _invoke_callback(callback=None, *args):
    if callback is None:
        return
    try:
        callback(*args)
    except Exception as e:
        logging.exception("Callback failed:", exc_info=e)


class Executor:
    """Run a function or a subprocess in a daemon thread, with line-by-line
    stdout callback and a finally callback."""

    def __init__(self):
        self._is_running = False
        self._process: subprocess.Popen | None = None
        self._exit_code = -1

    def exec_function(self, function, *args, line_callback=None, finally_callback=None):
        def _run_background():
            try:
                function(*args)
            except Exception as exception:
                self.write_exception(exception, line_callback=line_callback)
            finally:
                self._is_running = False
                _invoke_callback(finally_callback, self)

        # Clear the previous run's status: otherwise the sidebar keeps
        # reporting "Done with code: 0" from an earlier command for actions
        # that never spawn a subprocess (e.g. "Nothing to uninstall").
        self._exit_code = -1
        self._is_running = True

        thread = threading.Thread(target=_run_background, daemon=True)
        thread.start()

    @staticmethod
    def write_exception(exception: Exception, line_callback=None):
        if exception is None:
            return
        for line in (l for f in traceback.format_exception(exception) for l in f.splitlines()):
            _invoke_callback(line_callback, line)

    def exec_command(self, *args, env=None, line_callback=None, finally_callback: Callable[["Executor"], Any] = None):
        if self.is_running:
            # self._process is already None once a finished command's reader
            # has cleaned up but its finally_callback hasn't run yet, so don't
            # dereference it unconditionally.
            pid = self._process.pid if self._process is not None else '?'
            raise ValueError(f"Process is running: pid={pid}")

        # exec_function below resets _exit_code for us.
        self._process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)

        def _enqueue_output():
            encoding = sys.getdefaultencoding()
            process = self._process
            assert process is not None
            input_text_io = process.stdout
            assert input_text_io is not None

            # `errors='replace'`: installer output is not guaranteed to be
            # UTF-8 (uv's progress bars, a dependency's build log, cp1252 on
            # Windows). A single undecodable byte used to raise out of this
            # thread, which lost the rest of the log, left exit_code at -1,
            # and made _run_command_chain treat the command as failed and
            # abandon the rest of the install.
            #
            # Reading to EOF once and then wait()ing also replaces a
            # `while process.poll() is None` wrapper that re-entered readline
            # after EOF — harmless only because stderr is merged into this
            # pipe, which is what keeps EOF from arriving early.
            for buffer in iter(input_text_io.readline, b''):
                _invoke_callback(
                    line_callback, buffer.decode(encoding, errors='replace').rstrip()
                )

            input_text_io.close()
            self._exit_code = process.wait()
            self._process = None

        self.exec_function(_enqueue_output, finally_callback=finally_callback)

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def exit_code(self) -> int:
        return self._exit_code


class Installer(Executor):
    """Install/uninstall marimo into Blender's site-packages.

    Installs prefer ``uv`` (``uv pip install --python <blender-python>
    --target <site-packages>``), which is 10–100× faster than pip at
    resolving and downloading the transitive closure. A system ``uv`` on
    ``PATH`` (or in a common install dir) is used when present, otherwise an
    importable ``uv`` whose binary actually exists. When neither is available
    installs fall back to plain ``pip``, which is always present in Blender's
    Python. Either way wheels land in a location already on Blender's
    ``sys.path``.
    """

    # marimo declares its full transitive dep set in its own Requires-Dist, so
    # we let pip resolve those for us.
    #
    # Pinned to an exact version, not a range: marimo_patches reaches into
    # marimo's private internals (QueueManagerImpl, KernelManagerImpl,
    # _EXECUTOR_REGISTRY, launch_kernel's positional arguments), which carry
    # no compatibility promise and do move between releases — 0.23.9 changed
    # `Executor.execute_cell`'s signature, 0.24 turned
    # `KernelManagerImpl.start_kernel` and `SessionManager.shutdown` into
    # coroutines, and 0.26 moved every server option (port, host, token,
    # headless, …) out of `_server.start.start()` into the config manager,
    # turned `user_config` into a typed msgspec struct, dropped
    # `register_formatters`' `theme` argument and gave `launch_kernel` a
    # trailing `config_overrides`. A floating range means a reinstall can
    # silently land on a marimo the patches no longer fit. Bump this
    # deliberately, after re-checking the symbols marimo_patches touches.
    # 0.26.1 was diffed against 0.26.0: `launch_kernel`'s signature, the
    # executor registry / `DefaultExecutor`, `QueueManagerImpl.__init__`,
    # `restore_signals` / `start_parent_poller` and the `ThreadSafe*` stream
    # classes are all unchanged there.
    dependencies = [
        "marimo==0.26.1",
    ]

    def __init__(self):
        super().__init__()
        self._modules_cache: dict[str, bool] | None = None

    @staticmethod
    def _site_packages_path() -> str | None:
        """The site-packages this extension installs into.

        `sysconfig.get_paths()['purelib']` — Blender's own bundled
        site-packages — and deliberately *not* the first `site-packages` on
        `sys.path`. Once any installed extension ships wheels, Blender
        creates `extensions/.local/lib/pythonX.Y/site-packages` and puts it
        *earlier* on `sys.path`. That directory belongs to Blender's
        extension wheel sync, which deletes every package no enabled
        extension declares — so marimo installed there silently disappears
        on a later startup (or on any headless run). `purelib` is never
        pruned.

        Falls back to the first `site-packages` on `sys.path` outside a
        `.local` tree when purelib is missing or read-only (a
        system-packaged Blender).
        """
        purelib = sysconfig.get_paths().get('purelib')
        if purelib and os.path.isdir(purelib) and os.access(purelib, os.W_OK):
            return purelib
        candidates = [p for p in sys.path if p.endswith('site-packages')]
        blender_managed = os.sep + '.local' + os.sep
        return next(
            (p for p in candidates if blender_managed not in p),
            next(iter(candidates), None),
        )

    @staticmethod
    def _requirement_name(requirement: str) -> str:
        """The bare distribution/module name of a requirement string:
        ``marimo==0.26.1`` -> ``marimo``."""
        return re.split(r"[<>=!~\s\[]", requirement, maxsplit=1)[0]

    def get_required_modules(self) -> dict[str, bool]:
        """Map each required module name to whether it is installed in the
        managed site-packages.

        Scoped to the managed site-packages, not all of ``sys.path``: a copy
        installed elsewhere (e.g. Blender's bundled site-packages) would
        otherwise make a dependency look installed, so Install would skip it
        and the stale copy would keep being imported.

        Cached: the sidebar panel calls this on every redraw, and probing
        the filesystem per redraw makes the whole UI sticky once
        site-packages is populated. Install/uninstall completion
        invalidates the cache (see :meth:`_invalidating`).
        """
        if self._modules_cache is None:
            importlib.invalidate_caches()
            site_packages_path = self._site_packages_path()
            search_path = [site_packages_path] if site_packages_path else None
            # PathFinder, not importlib.util.find_spec: the latter answers
            # from sys.modules, so an already-imported marimo would still
            # read as "installed" right after its files were uninstalled.
            self._modules_cache = {
                name: importlib.machinery.PathFinder.find_spec(
                    name, path=search_path
                )
                is not None
                for name in map(self._requirement_name, self.dependencies)
            }
        return self._modules_cache

    def invalidate_modules_cache(self) -> None:
        self._modules_cache = None

    def _invalidating(self, finally_callback):
        """Wrap a finally_callback so completion refreshes the module cache."""
        def _finally(executor: "Executor") -> None:
            self.invalidate_modules_cache()
            _invoke_callback(finally_callback, executor)
        return _finally

    @staticmethod
    def _find_system_uv() -> str | None:
        """Locate a ``uv`` binary, tolerating a GUI-launched Blender's PATH.

        ``shutil.which`` only searches ``os.environ["PATH"]``. When Blender
        is launched from Finder/Dock (rather than a terminal) macOS gives it
        a minimal PATH that omits the dirs where uv is usually installed
        (Homebrew's ``/opt/homebrew/bin``, ``~/.local/bin``, ``~/.cargo/bin``,
        …) because those are only added by the shell's startup files. So we
        fall back to probing the common install locations directly.
        """
        found = shutil.which('uv')
        if found:
            return found
        exe = 'uv.exe' if os.name == 'nt' else 'uv'
        candidates = [
            '/opt/homebrew/bin',  # Homebrew on Apple Silicon
            '/usr/local/bin',  # Homebrew on Intel / manual installs
            os.path.expanduser('~/.local/bin'),  # uv's own installer
            os.path.expanduser('~/.cargo/bin'),  # cargo install uv
        ]
        for directory in candidates:
            path = os.path.join(directory, exe)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        return None

    @staticmethod
    def _importable_uv_has_binary() -> bool:
        """Whether an importable ``uv`` module can actually find its binary.

        The ``uv`` *module* can be importable while the ``uv`` *binary* it
        execs is absent — e.g. a prior ``pip install --target uv`` whose
        scripts never landed where ``find_uv_bin`` looks. In that state
        ``python -m uv`` raises ``UvNotFound``, so the module must not be
        treated as a usable uv.
        """
        try:
            import uv
            uv.find_uv_bin()
            return True
        except Exception:
            return False

    @classmethod
    def _uv_command(cls) -> list[str] | None:
        """How to invoke uv, preferring a uv already on the system.

        Returns ``["<path>"]`` for a uv on ``PATH`` (or a common install
        location), ``[python, "-m", "uv"]`` if the uv package is importable
        *and* its binary exists, or ``None`` when no usable uv is available
        (callers fall back to pip).
        """
        system_uv = cls._find_system_uv()
        if system_uv:
            return [system_uv]
        if importlib.util.find_spec('uv') is not None and cls._importable_uv_has_binary():
            return [sys.executable, '-m', 'uv']
        return None

    @classmethod
    def _describe_uv(cls) -> str:
        """Human-readable note for the log box about which installer is used."""
        system_uv = cls._find_system_uv()
        if system_uv:
            return f"Using system uv: {system_uv}"
        if cls._uv_command() is not None:
            return f"Using bundled uv: {sys.executable} -m uv"
        return f"No usable uv found — falling back to pip: {sys.executable} -m pip"

    @staticmethod
    def _subprocess_env(site_packages_path: str | None) -> dict[str, str] | None:
        """Env that lets a fresh ``python -m uv`` import a uv installed into
        the extension's ``--target`` site-packages (not on a subprocess's
        default ``sys.path``)."""
        if not site_packages_path:
            return None
        env = dict(os.environ)
        existing = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = site_packages_path + os.pathsep + existing if existing else site_packages_path
        return env

    def _run_command_chain(self, commands, env, line_callback, finally_callback) -> None:
        """Run subprocess commands sequentially, aborting if one fails.

        ``line_callback`` is forwarded to every command; ``finally_callback``
        fires exactly once, after the last command or the first failure.
        """
        if not commands:
            _invoke_callback(finally_callback, self)
            return

        head, *tail = commands

        def _after(executor: "Executor") -> None:
            if executor.exit_code != 0:
                _invoke_callback(finally_callback, executor)
                return
            self._run_command_chain(tail, env, line_callback, finally_callback)

        self.exec_command(*head, env=env, line_callback=line_callback, finally_callback=_after)

    def _install_commands(self, packages, target_option) -> list[list[str]]:
        """Command chain to install ``packages``.

        Uses uv when one is genuinely usable (see :meth:`_uv_command`).
        Otherwise falls back to plain ``pip install`` — always present in
        Blender's Python — running ``ensurepip`` first only if pip is missing.
        """
        uv = self._uv_command()
        if uv is not None:
            # --upgrade so an existing install moves to the latest release
            # (within the version pin) instead of being audited as satisfied.
            return [[
                *uv, 'pip', 'install',
                '--upgrade',
                '--python', sys.executable,
                *target_option,
                *packages,
            ]]

        commands = []
        if importlib.util.find_spec('pip') is None:
            commands.append([sys.executable, '-m', 'ensurepip'])
        commands.append([
            sys.executable, '-m', 'pip', 'install',
            *target_option,
            '--disable-pip-version-check',
            '--no-input',
            '--exists-action', 'i',
            '--upgrade',
            *packages,
        ])
        return commands

    def _warn_shadowing_copies(self, site_packages_path, line_callback) -> None:
        """Report copies of our dependencies installed outside the managed
        site-packages (e.g. Blender's bundled one).

        Those copies are not touched by install/uninstall here, but they
        keep the modules importable — so a stale version can silently be
        used whenever the managed dir has no copy. Not removed
        automatically: other add-ons may rely on them.
        """
        wanted = {
            self._canonical(self._requirement_name(d))
            for d in self.dependencies
        }
        # Compared by realpath: the same directory can be spelled differently
        # in sys.path than in the install target (symlinked Blender bundles,
        # trailing separators), and a mismatch would warn about the managed
        # copy shadowing itself.
        target = os.path.realpath(site_packages_path) if site_packages_path else None
        other_paths = [
            p
            for p in sys.path
            if p.endswith('site-packages')
            and os.path.isdir(p)
            and os.path.realpath(p) != target
        ]
        for path in other_paths:
            for dist in importlib.metadata.distributions(path=[path]):
                name = dist.metadata["Name"]
                if not name or self._canonical(name) not in wanted:
                    continue
                _invoke_callback(
                    line_callback,
                    f"Warning: {name} {dist.version} is also installed in "
                    f"{path} (not managed by this extension) and may shadow "
                    f"the managed copy. Remove it with: "
                    f"{sys.executable} -m pip uninstall {name}",
                )

    def install_python_modules(self, line_callback=None, finally_callback=None):
        site_packages_path = self._site_packages_path()
        target_option = ['--target', site_packages_path] if site_packages_path else []

        # Migration path: users coming from the old vendored-marimo addon
        # have a symlink at site-packages/marimo pointing into the addon dir.
        # pip --target then trips over `shutil.move` on a symlink. Clear it
        # before installing.
        if site_packages_path:
            marimo_path = os.path.join(site_packages_path, 'marimo')
            if os.path.islink(marimo_path) or (os.path.exists(marimo_path) and not os.path.isdir(marimo_path)):
                os.unlink(marimo_path)
                print(f'Removed legacy marimo symlink: {marimo_path}')

        # Install the requirement strings, not the bare module names that
        # get_required_modules() is keyed by: handing pip `marimo` instead of
        # `marimo==0.26.1` throws the pin away and installs whatever is
        # newest, which is how an addon pinned to <0.24 ended up running
        # marimo 0.25.
        installed = self.get_required_modules()
        missing = [
            d for d in self.dependencies
            if not installed.get(self._requirement_name(d), False)
        ]
        if not missing:
            # Still run the installer so the user gets feedback in the log
            # box — and so `--upgrade` moves an off-pin copy onto the pin.
            missing = list(self.dependencies)

        _invoke_callback(line_callback, self._describe_uv())
        self._warn_shadowing_copies(site_packages_path, line_callback)
        self._run_command_chain(
            self._install_commands(missing, target_option),
            self._subprocess_env(site_packages_path),
            line_callback,
            self._invalidating(finally_callback),
        )

    def install_python_module(self, module_name, line_callback=None, finally_callback=None):
        site_packages_path = self._site_packages_path()
        target_option = ['--target', site_packages_path] if site_packages_path else []
        _invoke_callback(line_callback, self._describe_uv())
        self._run_command_chain(
            self._install_commands(module_name.split(), target_option),
            self._subprocess_env(site_packages_path),
            line_callback,
            self._invalidating(finally_callback),
        )

    @staticmethod
    def _canonical(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    def _target_removal_set(self, site_packages_path: str | None) -> list[str]:
        """Our dependencies plus their transitive requirements, restricted to
        distributions actually installed in the target site-packages.

        Install pulls in marimo's whole dependency closure, so a proper
        uninstall must remove that closure — not just ``marimo`` itself,
        which would leave ~100 orphaned packages behind.
        """
        if not site_packages_path:
            return []
        in_target: dict[str, tuple[str, importlib.metadata.Distribution]] = {}
        for dist in importlib.metadata.distributions(path=[site_packages_path]):
            name = dist.metadata["Name"]
            if name:
                in_target[self._canonical(name)] = (name, dist)

        stack = [
            self._canonical(self._requirement_name(d))
            for d in self.dependencies
        ]
        seen: set[str] = set()
        removal: list[str] = []
        while stack:
            key = stack.pop()
            if key in seen or key not in in_target:
                continue
            seen.add(key)
            name, dist = in_target[key]
            removal.append(name)
            for req in dist.requires or []:
                stack.append(
                    self._canonical(re.split(r"[<>=!~;\s\[(]", req, maxsplit=1)[0])
                )
        return removal

    def _unload_target_modules(self, site_packages_path: str, packages: list[str], line_callback=None) -> None:
        """Purge the removed distributions' modules from ``sys.modules``.

        Deleting files from disk does not touch the running interpreter: an
        already-imported ``marimo`` stays importable until Blender restarts,
        and a later re-install would keep serving the stale in-memory modules
        instead of the fresh code. Must run *before* the uninstall subprocess,
        while each dist's file list / ``top_level.txt`` is still on disk.
        """
        removal = {self._canonical(p) for p in packages}
        top_level: set[str] = set()
        for dist in importlib.metadata.distributions(path=[site_packages_path]):
            name = dist.metadata["Name"]
            if not name or self._canonical(name) not in removal:
                continue
            text = dist.read_text("top_level.txt")
            if text:
                top_level.update(line.strip() for line in text.splitlines() if line.strip())
                continue
            # Wheels built with hatchling/flit ship no top_level.txt; derive
            # the importable names from the installed file list instead.
            for file in dist.files or []:
                root = file.parts[0]
                if root in ("..", "__pycache__") or root.endswith((".dist-info", ".data")):
                    continue
                if root.endswith(".py"):
                    top_level.add(root[:-3])
                elif root.endswith((".so", ".pyd")):
                    top_level.add(root.split(".", 1)[0])
                elif "." not in root:
                    top_level.add(root)

        prefix = os.path.realpath(site_packages_path) + os.sep
        unloaded = 0
        for module_name in list(sys.modules):
            if module_name.split(".", 1)[0] not in top_level:
                continue
            origin = getattr(sys.modules[module_name], "__file__", None)
            if origin and not os.path.realpath(origin).startswith(prefix):
                continue  # same name, but imported from outside the target
            del sys.modules[module_name]
            unloaded += 1
        if unloaded:
            _invoke_callback(line_callback, f"Unloaded {unloaded} module(s) from the running interpreter.")

    def uninstall_python_modules(self, line_callback=None, finally_callback=None):
        site_packages_path = self._site_packages_path()
        self._warn_shadowing_copies(site_packages_path, line_callback)
        packages = self._target_removal_set(site_packages_path)
        if not packages:
            _invoke_callback(line_callback, "Nothing to uninstall.")
            self._exit_code = -1  # no command ran; don't show a stale status
            self.invalidate_modules_cache()
            _invoke_callback(finally_callback, self)
            return

        self._unload_target_modules(site_packages_path, packages, line_callback)
        _invoke_callback(line_callback, self._describe_uv())
        uv = self._uv_command()
        if uv is not None:
            commands = [[
                *uv, 'pip', 'uninstall',
                '--python', sys.executable,
                '--target', site_packages_path,
                *packages,
            ]]
        else:
            # pip has no --target for uninstall; _subprocess_env puts the
            # target site-packages on the subprocess's PYTHONPATH so pip can
            # find (and remove) the distributions installed there.
            commands = [[
                sys.executable, '-m', 'pip', 'uninstall', '--yes', *packages,
            ]]
        self._run_command_chain(
            commands,
            self._subprocess_env(site_packages_path),
            line_callback,
            self._invalidating(finally_callback),
        )

    def list_python_modules(self, line_callback=None, finally_callback=None):
        # PYTHONPATH via _subprocess_env so the listing includes the managed
        # site-packages — a bare `pip list` only sees Blender's bundled one.
        self.exec_command(
            sys.executable, '-m', 'pip', 'list', '-v',
            env=self._subprocess_env(self._site_packages_path()),
            line_callback=line_callback, finally_callback=finally_callback
        )


def _open_app_window(url: str, width: int = 340, height: int = 240):
    """Open *url* in a chromeless app window. Falls back to webbrowser."""
    chrome_candidates = [
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
        'google-chrome',
        'chromium-browser',
        'chromium',
    ]
    profile_dir = os.path.expanduser('~/.marimo-blender-chrome-profile')

    for path in chrome_candidates:
        try:
            subprocess.Popen([
                path,
                f'--app={url}',
                f'--window-size={width},{height}',
                f'--user-data-dir={profile_dir}',
            ])
            return
        except (FileNotFoundError, OSError):
            continue
    import webbrowser
    webbrowser.open(url)


# Modules Blender imports while starting up, from its own bundled
# site-packages, before any extension code runs. `sys.modules` pins whichever
# copy was imported first, so a newer copy in the managed site-packages is
# never used — even though that directory sits *earlier* on `sys.path`.
#
# `typing_extensions` is the one that matters: Blender 5.2 bundles 4.14.1 and
# imports it during startup (via cattrs, for the extensions system), while
# anyio >= 4.15 — pulled in by starlette, which marimo's server runs on —
# does `from typing_extensions import sentinel` and needs >= 4.16.0. Without
# this, every marimo HTTP route answers 500 with "cannot import name
# 'sentinel' from 'typing_extensions'".
_SHADOWED_MODULES = ('typing_extensions',)


def prefer_managed_modules(names=_SHADOWED_MODULES, line_callback=None) -> None:
    """Re-import `names` from the managed site-packages when the copy already
    in `sys.modules` came from somewhere else (usually Blender's bundled
    site-packages).

    Only modules that the managed site-packages actually provides are
    touched; anything else keeps the copy it has. Already-imported modules
    hold on to the names they bound from the old copy, which is fine for
    pure-Python compatibility shims like `typing_extensions` — do not extend
    this to C extensions (numpy & co.), where two live copies are unsafe.
    """
    site_packages_path = Installer._site_packages_path()
    if not site_packages_path:
        return
    prefix = os.path.realpath(site_packages_path) + os.sep
    importlib.invalidate_caches()
    for name in names:
        stale = sys.modules.get(name)
        if stale is None:
            continue  # not imported yet: normal sys.path order will win
        origin = getattr(stale, '__file__', None)
        if origin and os.path.realpath(origin).startswith(prefix):
            continue  # already the managed copy
        if importlib.machinery.PathFinder.find_spec(
            name, path=[site_packages_path]
        ) is None:
            continue  # no managed copy to prefer
        shadowed = [
            key for key in sys.modules
            if key == name or key.startswith(name + '.')
        ]
        removed = {key: sys.modules.pop(key) for key in shadowed}
        try:
            fresh = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            sys.modules.update(removed)
            logging.warning("Could not reload %s from %s: %s", name, site_packages_path, exc)
            continue
        _invoke_callback(
            line_callback,
            f"Using {name} from {getattr(fresh, '__file__', site_packages_path)} "
            f"instead of {origin}",
        )


class Server(Executor):
    def __init__(self):
        super().__init__()
        self._port: int | None = None
        self._app_view: bool = False

    def start(self, port, filename, mode=None, line_callback=None, finally_callback=None):
        # Before anything imports marimo: make sure the managed copies of the
        # modules Blender already imported from its bundled site-packages win.
        prefer_managed_modules(line_callback=line_callback)

        # Apply marimo patches + register the main-thread pump on Blender's
        # main thread BEFORE we spawn the server thread. The executor must be
        # registered before any session/kernel construction, and
        # bpy.app.timers.register requires the main thread.
        from . import main_thread, marimo_patches
        marimo_patches.apply()
        main_thread.ensure_registered()

        def server_thread_function(port: int, filename: str, mode):
            import signal
            from marimo._server.start import start
            from marimo._utils.net import find_free_port
            from marimo._session.model import SessionMode
            if mode is None:
                mode = SessionMode.EDIT
            from marimo._server.workspace import EmptyWorkspace, infer_workspace
            from marimo._cli.parse_args import parse_args
            from marimo._config.manager import get_default_config_manager

            # marimo + uvicorn install signal handlers (signal.signal and
            # loop.add_signal_handler). Both only work on the main thread, but
            # we run in a daemon thread inside Blender. Swallow the errors so
            # the server can finish starting.
            original_signal = signal.signal

            def patched_signal(signum, handler):
                try:
                    return original_signal(signum, handler)
                except ValueError:
                    return None

            signal.signal = patched_signal

            loop_patches = []
            try:
                from asyncio import unix_events
            except ImportError:
                unix_events = None
            if unix_events is not None:
                loop_cls = unix_events._UnixSelectorEventLoop
                orig_add = loop_cls.add_signal_handler
                orig_remove = loop_cls.remove_signal_handler

                def safe_add(self, sig, callback, *args):
                    try:
                        return orig_add(self, sig, callback, *args)
                    except (ValueError, RuntimeError):
                        return None

                def safe_remove(self, sig):
                    try:
                        return orig_remove(self, sig)
                    except (ValueError, RuntimeError):
                        return False

                loop_cls.add_signal_handler = safe_add
                loop_cls.remove_signal_handler = safe_remove
                loop_patches.append((loop_cls, orig_add, orig_remove))

            _registry_path = None
            try:
                # Blender's cwd is often `/` (or the app bundle) when launched
                # from the Dock, which marimo can't write to. Default new
                # notebooks to the user's home dir.
                if not filename:
                    os.chdir(os.path.expanduser("~"))

                self._port = find_free_port(port, addr="127.0.0.1")
                self._app_view = (mode == SessionMode.RUN)

                if self._app_view:
                    import threading as _threading
                    _snap_port = self._port
                    def _delayed_open():
                        import time
                        time.sleep(0.8)
                        _open_app_window(f"http://127.0.0.1:{_snap_port}")
                    _threading.Thread(target=_delayed_open, daemon=True).start()

                # Write directly to the marimo-pair server registry so
                # auto-discovery works (equivalent to running marimo --no-token).
                # We bypass marimo's ServerRegistryWriter and write the JSON
                # file directly to guarantee it's created before start() blocks.
                try:
                    import json
                    from datetime import datetime, timezone
                    from pathlib import Path
                    _servers_dir = (
                        Path(os.environ["XDG_STATE_HOME"])
                        if "XDG_STATE_HOME" in os.environ
                        else Path.home() / ".local" / "state"
                    ) / "marimo" / "servers"
                    _servers_dir.mkdir(parents=True, exist_ok=True)
                    _registry_path = _servers_dir / f"127.0.0.1_{self._port}.json"
                    _registry_path.write_text(json.dumps({
                        "server_id": f"127.0.0.1:{self._port}",
                        "pid": os.getpid(),
                        "host": "127.0.0.1",
                        "port": self._port,
                        "base_url": "",
                        "started_at": datetime.now(timezone.utc).isoformat(),
                        "version": "unknown",
                    }, indent=2))
                except Exception:
                    _registry_path = None

                workspace = infer_workspace(filename) if filename else EmptyWorkspace()

                # marimo 0.26 moved the server options out of start()'s
                # signature and into the config manager, so what used to be
                # keyword arguments are now a `server` override layer. The
                # overrides sit above the user's marimo.toml, so an existing
                # config can't move the server off the port/host/token we
                # need (`token: False` is marimo's "no auth" setting, the
                # equivalent of the old `AuthToken("")`). `session_ttl: None`
                # means a disconnected session lives forever, matching the
                # old `ttl_seconds=None`; headless keeps marimo from opening
                # a browser in app view, where we open our own window.
                config_manager = get_default_config_manager(
                    current_path=filename or None
                ).with_overrides(
                    {
                        "server": {
                            "host": "127.0.0.1",
                            "port": self._port,
                            "headless": mode == SessionMode.RUN,
                            "token": False,
                            "include_code": True,
                            "redirect_console_to_browser": False,
                            "skew_protection": False,
                            "watch": False,
                            "session_ttl": None,
                        }
                    }
                )
                start(
                    workspace=workspace,
                    config_manager=config_manager,
                    mode=mode,
                    development_mode=True,
                    quiet=False,
                    cli_args=parse_args(()),
                    argv=[],
                )
            finally:
                if _registry_path is not None:
                    try:
                        _registry_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                signal.signal = original_signal
                for loop_cls, orig_add, orig_remove in loop_patches:
                    loop_cls.add_signal_handler = orig_add
                    loop_cls.remove_signal_handler = orig_remove
                self._port = None
                self._app_view = False
        self.exec_function(server_thread_function, port, filename, mode, line_callback=line_callback, finally_callback=finally_callback)

    def open_browser(self):
        url = f"http://127.0.0.1:{self._port}"
        if self._app_view:
            _open_app_window(url)
        else:
            import webbrowser
            webbrowser.open(url)

    def stop(self):
        """Shut down marimo's kernel sessions, then signal uvicorn to exit.

        Stopping the sessions first is essential, not cosmetic. marimo only
        wires SessionManager.shutdown() (which sends StopKernelCommand to each
        kernel) to its signal-based InterruptHandler (SIGINT/SIGTERM). We
        trigger shutdown programmatically via `should_exit`, so no signal ever
        fires and the kernel is never told to stop. Its control loop then
        stays blocked forever in `run_in_executor(None, control_queue.get)`.
        That executor worker is a *non-daemon* thread, so Python's
        `concurrent.futures.thread._python_exit` atexit handler blocks
        joining it at interpreter shutdown — freezing Blender on quit.

        Sending StopKernelCommand lets the control loop break, the kernel's
        asyncio.run() finish, and its default executor shut down cleanly.
        """
        from . import marimo_patches
        uv_server = marimo_patches.get_running_uvicorn_server()
        if uv_server is None:
            return

        try:
            app = uv_server.config.app
            session_manager = app.state.session_manager
        except Exception as exc:  # noqa: BLE001
            logging.warning("Could not reach marimo session manager: %s", exc)
            session_manager = None

        if session_manager is not None:
            # Send StopKernelCommand directly first so the kernel control loop
            # exits even if the broader shutdown() trips on event-loop-bound
            # cleanup (Session.close() runs room.close() before close_kernel()).
            # For threading kernels close_kernel() is just a thread-safe queue
            # put and does not block.
            for session in list(session_manager.sessions.values()):
                try:
                    session._kernel_manager.close_kernel()
                except Exception as exc:  # noqa: BLE001
                    logging.warning("close_kernel failed: %s", exc)
            try:
                # marimo >= 0.24 made SessionManager.shutdown a coroutine.
                # We run on Blender's main thread, not the server's event
                # loop, so there is nothing to await it with; call the
                # synchronous close_all_sessions() it wraps instead. What we
                # skip (LSP server, file watchers) dies with the process.
                if inspect.iscoroutinefunction(session_manager.shutdown):
                    session_manager.close_all_sessions()
                else:
                    session_manager.shutdown()
            except Exception as exc:  # noqa: BLE001
                logging.warning("marimo session manager shutdown failed: %s", exc)

        uv_server.should_exit = True

    @property
    def port(self) -> int | None:
        return self._port


installer = Installer()
server = Server()
