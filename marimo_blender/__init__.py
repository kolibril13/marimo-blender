import bpy

from .preferences import (
    MarimoAddonPreferences,
    InstallPythonModules,
    InstallPythonModule,
    UninstallPythonModules,
    ListPythonModules,
    StartMarimoServer,
    StartWithExample,
    StopMarimoServer,
    cleanup_redraw_timer,
    draw_preferences,
)


def marimo_header_btn(self: bpy.types.Menu, context):
    self.layout.operator(StartMarimoServer.bl_idname, icon='CONSOLE', text="")


class MARIMO_PT_main_panel(bpy.types.Panel):
    bl_label = "Notebook"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Marimo'

    def draw(self, context):
        prefs = context.preferences.addons[__package__].preferences
        draw_preferences(self.layout, prefs)


classes = (
    MARIMO_PT_main_panel,
    MarimoAddonPreferences,
    InstallPythonModules,
    InstallPythonModule,
    UninstallPythonModules,
    ListPythonModules,
    StartMarimoServer,
    StartWithExample,
    StopMarimoServer,
)


_SERVER_STOP_TIMEOUT = 3.0  # max seconds to wait for the uvicorn thread to exit
_SERVER_DRAIN_INTERVAL = 0.01


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.VIEW3D_HT_header.append(marimo_header_btn)


def unregister():
    import time
    from . import addon_setup, main_thread

    bpy.types.VIEW3D_HT_header.remove(marimo_header_btn)
    cleanup_redraw_timer()
    for cls in reversed(classes):
        if hasattr(cls, 'bl_rna'):
            bpy.utils.unregister_class(cls)

    # Stop the server, then keep draining the main-thread queue until it exits.
    # The drain must happen here because the bpy timer cannot fire while this
    # function blocks the main thread.
    addon_setup.server.stop()
    deadline = time.monotonic() + _SERVER_STOP_TIMEOUT
    while addon_setup.server.is_running and time.monotonic() < deadline:
        main_thread.drain_sync()
        time.sleep(_SERVER_DRAIN_INTERVAL)

    main_thread.unregister()
