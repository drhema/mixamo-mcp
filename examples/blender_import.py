"""Download an FBX with the local API and import it into the current Blender scene.

    blender -b --python-exit-code 1 --python examples/blender_import.py -- --character "Y Bot" --motion "Body Block" --save-blend shot.blend
    blender -b --python-exit-code 1 --python examples/blender_import.py -- --template "My Stickman" --character-only

In background mode a .blend is saved beside the FBX unless --save-blend is specified.
"""

import os
import sys
import uuid
from pathlib import Path

import bpy

# Blender's embedded Python need only locate the adjacent, standard-library client.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from python_client import parser, run


def main():
    arg_parser = parser()
    arg_parser.description = "Download an FBX and import it into Blender."
    arg_parser.add_argument("--save-blend", type=Path, help="save a new .blend copy of the resulting scene")
    script_args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    args = arg_parser.parse_args(script_args)
    blend_path = args.save_blend.expanduser().resolve() if args.save_blend else None
    if blend_path and (blend_path.suffix.lower() != ".blend" or blend_path.exists()):
        raise ValueError("--save-blend must point to a new .blend file.")
    fbx = run(args)
    if not blend_path and bpy.app.background:
        blend_path = fbx.with_suffix(".blend")
    if blend_path and blend_path.exists():
        raise FileExistsError(f"Choose a new --save-blend path. {blend_path} already exists.")

    before = set(bpy.data.objects)
    result = bpy.ops.import_scene.fbx(filepath=str(fbx))
    imported = set(bpy.data.objects) - before
    if "FINISHED" not in result or not any(obj.type == "ARMATURE" for obj in imported):
        raise RuntimeError(f"Blender did not import an armature from {fbx}.")
    print(f"Imported {len(imported)} objects from {fbx.name}.")
    if blend_path:
        blend_path.parent.mkdir(parents=True, exist_ok=True)
        # Saving a copy keeps an open project intact. Write in the final folder so
        # Blender resolves relative assets correctly, then publish without replacing another file.
        pending = blend_path.parent / f".mixamo-{uuid.uuid4().hex}.blend"
        try:
            result = bpy.ops.wm.save_as_mainfile(filepath=str(pending), copy=True)
            if "FINISHED" not in result:
                raise RuntimeError("Blender could not save the scene.")
            os.link(pending, blend_path)
        finally:
            pending.unlink(missing_ok=True)
        print(f"Saved {blend_path}")


if __name__ == "__main__":
    main()
