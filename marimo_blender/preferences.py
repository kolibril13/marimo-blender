import os

import bpy

from . import addon_setup

_EXAMPLES_DIR = os.path.join(os.path.dirname(__file__), "examples")

_LINES: list[str] = []


def _lines_append(line: str):
    if line.startswith('\r') and len(_LINES) > 0:
        del _LINES[-1]
        line = line[1:]
    _LINES.append(line)


def _tag_redraw_sidebars():
    """Tag the View3D sidebar regions for redraw. Main thread only."""
    for wm in bpy.data.window_managers:
        for window in wm.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    for region in area.regions:
                        if region.type == 'UI':
                            region.tag_redraw()
    return None


def _resolve_filename(raw: str) -> str:
    """Absolute path for the notebook the user typed in the sidebar.

    The field is a plain text property, so it can hold `~/notes.py`, a path
    relative to Blender's cwd, or Blender's own `//next-to-the-blend-file`
    form. marimo expands none of those, so without this the server opens
    (or creates) a notebook somewhere other than where the user meant.
    """
    if not raw:
        return raw
    return os.path.abspath(os.path.expanduser(bpy.path.abspath(raw)))


def cleanup_redraw_timer():
    """Drop a pending redraw timer. Called on unregister so a queued callback
    cannot fire into the unloaded module."""
    try:
        if bpy.app.timers.is_registered(_tag_redraw_sidebars):
            bpy.app.timers.unregister(_tag_redraw_sidebars)
    except (ValueError, RuntimeError):
        pass


def _request_redraw(*_args):
    """Thread-safe redraw request for the installer/server callbacks.

    Worker threads must not call region.tag_redraw() directly: tagging
    doesn't wake Blender's event loop, so with an idle UI the update (log
    lines, the final "Done" state) only renders on the next input event —
    completion appears to take seconds until the mouse moves. Registering
    a timer is thread-safe, wakes the event loop immediately, and runs the
    tagging on the main thread. is_registered coalesces bursts of log
    lines into a single pending redraw.
    """
    try:
        if not bpy.app.timers.is_registered(_tag_redraw_sidebars):
            bpy.app.timers.register(_tag_redraw_sidebars, first_interval=0.0)
    except ValueError:
        pass  # lost a register race with another worker thread — fine


class InstallPythonModules(bpy.types.Operator):
    """Install Python Module marimo dependencies"""
    bl_idname = 'marimo.install_python_modules'
    bl_label = 'Install Python Modules'
    bl_options = {'REGISTER', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return not addon_setup.installer.is_running

    def execute(self, context):
        _LINES.clear()
        addon_setup.installer.install_python_modules(
            line_callback=lambda line: _lines_append(line) or _request_redraw(),
            finally_callback=_request_redraw,
        )
        return {'FINISHED'}


class InstallPythonModule(bpy.types.Operator):
    """Install Python Module """
    bl_idname = 'marimo.install_python_module'
    bl_label = 'Install Python Module'
    bl_options = {'REGISTER', 'INTERNAL'}

    module_name: bpy.props.StringProperty(name="Module Name", default="")

    @classmethod
    def poll(cls, context):
        return not addon_setup.installer.is_running

    def execute(self, context):
        _LINES.clear()
        addon_setup.installer.install_python_module(
            self.module_name,
            line_callback=lambda line: _lines_append(line) or _request_redraw(),
            finally_callback=_request_redraw,
        )
        return {'FINISHED'}


class UninstallPythonModules(bpy.types.Operator):
    """Uninstall Python Module marimo dependencies"""
    bl_idname = 'marimo.uninstall_python_modules'
    bl_label = 'Uninstall Python Modules'
    bl_options = {'REGISTER', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        # Also blocked while the server runs: uninstalling would pull
        # marimo's files out from under the live kernel.
        return (
            not addon_setup.installer.is_running
            and not addon_setup.server.is_running
        )

    def execute(self, context):
        _LINES.clear()
        addon_setup.installer.uninstall_python_modules(
            line_callback=lambda line: _lines_append(line) or _request_redraw(),
            finally_callback=_request_redraw,
        )
        return {'FINISHED'}


class ListPythonModules(bpy.types.Operator):
    """List Python Modules"""
    bl_idname = 'marimo.list_python_modules'
    bl_label = 'List Python Modules'
    bl_options = {'REGISTER', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return not addon_setup.installer.is_running

    def execute(self, context):
        _LINES.clear()
        addon_setup.installer.list_python_modules(
            line_callback=lambda line: _lines_append(line) or _request_redraw(),
            finally_callback=_request_redraw,
        )
        return {'FINISHED'}


class StartMarimoServer(bpy.types.Operator):
    """Start Marimo Server if not exist then open Browser"""
    bl_idname = 'marimo.start_server_or_open_browser'
    bl_label = 'Start Notebook Server'
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return not addon_setup.installer.is_running

    def execute(self, context):
        if not addon_setup.server.is_running:
            _LINES.clear()
            prefs = context.preferences.addons[__package__].preferences
            addon_setup.server.start(
                prefs.port,
                _resolve_filename(prefs.filename),
                line_callback=lambda line: _lines_append(line) or _request_redraw(),
                finally_callback=_request_redraw,
            )
        else:
            addon_setup.server.open_browser()
        return {'FINISHED'}


class StartWithExample(bpy.types.Operator):
    """Start Marimo server with a bundled example notebook"""
    bl_idname = 'marimo.start_with_example'
    bl_label = 'Start with Example'
    bl_options = {'REGISTER', 'INTERNAL'}

    filepath: bpy.props.StringProperty()
    app_view: bpy.props.BoolProperty(default=False)

    @classmethod
    def poll(cls, context):
        return not addon_setup.installer.is_running and not addon_setup.server.is_running

    def execute(self, context):
        from marimo._session.model import SessionMode
        prefs = context.preferences.addons[__package__].preferences
        prefs.filename = self.filepath
        _LINES.clear()
        mode = SessionMode.RUN if self.app_view else SessionMode.EDIT
        addon_setup.server.start(
            prefs.port,
            _resolve_filename(prefs.filename),
            mode=mode,
            line_callback=lambda line: _lines_append(line) or _request_redraw(),
            finally_callback=_request_redraw,
        )
        return {'FINISHED'}


class StopMarimoServer(bpy.types.Operator):
    """Stop Marimo Server if exist"""
    bl_idname = 'marimo.stop_server'
    bl_label = 'Stop Notebook Server'
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return addon_setup.server.is_running

    def execute(self, context):
        addon_setup.server.stop()
        return {'FINISHED'}


def draw_preferences(layout: bpy.types.UILayout, prefs: "MarimoAddonPreferences"):
    modules = addon_setup.installer.get_required_modules()
    all_installed = all(modules.values())

    # ── Launch ─────────────────────────────────────────────────
    is_running = addon_setup.server.is_running
    launch_header, launch_body = layout.panel("marimo_launch", default_closed=False)
    launch_header.label(text="Launch", icon='PLAY')
    if launch_body is not None:
        row = launch_body.row(align=True)
        split = row.split(factor=0.33)
        split.prop(prefs, 'port')
        split.prop(prefs, 'filename', text="", icon='FILE_SCRIPT')

        if is_running:
            launch_body.label(
                text=f"Server running on http://127.0.0.1:{addon_setup.server.port}",
                icon='RADIOBUT_ON',
            )
            actions = launch_body.row(align=True)
            actions.scale_y = 1.4
            actions.operator(StartMarimoServer.bl_idname, icon='URL', text="Open in Browser")
            actions.operator(StopMarimoServer.bl_idname, icon='X', text="Stop")
        else:
            big = launch_body.row()
            big.scale_y = 1.4
            big.enabled = all_installed
            big.operator(StartMarimoServer.bl_idname, icon='URL', text="Start Notebook Server")
            example_row = launch_body.row(align=True)
            example_row.enabled = all_installed
            op = example_row.operator(StartWithExample.bl_idname, icon='FILE_SCRIPT', text="Example 1")
            op.filepath = os.path.join(_EXAMPLES_DIR, "move_cube.py")
            op.app_view = False
            op = example_row.operator(StartWithExample.bl_idname, icon='PLAY', text="Example 1 (App)")
            op.filepath = os.path.join(_EXAMPLES_DIR, "move_cube.py")
            op.app_view = True

            if not all_installed:
                launch_body.label(text="Install dependencies first ↓", icon='INFO')

    # ── Dependencies ───────────────────────────────────────────
    deps_header, deps_body = layout.panel("marimo_dependencies", default_closed=all_installed)
    deps_header.label(
        text="Dependencies",
        icon='CHECKMARK' if all_installed else 'ERROR',
    )
    if deps_body is not None:
        install_row = deps_body.row()
        install_row.alert = not all_installed
        install_row.enabled = not all_installed
        install_row.operator(InstallPythonModules.bl_idname, icon="PREFERENCES")

        deps_body.label(text="Required Python Modules:")
        flow = deps_body.row(align=True).grid_flow(align=True)
        for name, is_installed in modules.items():
            flow.row().label(text=name, icon='CHECKMARK' if is_installed else 'ERROR')

        row = deps_body.row()
        row.operator(UninstallPythonModules.bl_idname, text="Uninstall")
        row.operator(ListPythonModules.bl_idname, text="List Modules")

        row = deps_body.row(align=True)
        row.operator(InstallPythonModule.bl_idname, icon='PLUS', text='pip install').module_name = prefs.module_name
        row.prop(prefs, 'module_name', text='')

        # Logs (collapsible within Dependencies)
        col = deps_body.column(align=False)
        log_row = col.row(align=True)
        log_row.prop(
            prefs, 'show_logs',
            icon='TRIA_DOWN' if prefs.show_logs else 'TRIA_RIGHT',
            icon_only=True,
            emboss=False,
        )
        log_row.label(text='Logs')
        exit_code = addon_setup.installer.exit_code
        if addon_setup.installer.is_running:
            log_row.label(text="Processing ...", icon='SORTTIME')
        elif exit_code >= 0:
            log_row.label(
                text=f"Done with code: {exit_code}",
                icon='CHECKMARK' if exit_code == 0 else 'ERROR',
            )

        if prefs.show_logs:
            box = col.box().column(align=True)
            for line in _LINES:
                box.label(text=line)


class MarimoAddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    port: bpy.props.IntProperty(
        name="Port",
        default=2718,
    )
    filename: bpy.props.StringProperty(name="Notebook File Path", description="Leave empty to edit a new file", default="", subtype='FILE_PATH')
    show_logs: bpy.props.BoolProperty(default=False)
    module_name: bpy.props.StringProperty(name="Module Name", default="")

    def draw(self, context: bpy.types.Context):
        self.layout.label(text="Settings available in 3D View > Sidebar (N) > Marimo", icon='INFO')
