"""Blender integration tests with real FBX files and generated, local test motion."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from mixamo_local.blender import (
    BlenderError, blender_executable, build_stickman, normalize_settings, validate_fbx,
)


class TemplateTest(unittest.TestCase):
    def test_invalid_settings(self):
        for value in ({"arm_length": float("nan")}, {"arm_length": True},
                      {"shirt_color": "red"}, {"head_size": 3}, {"shrt_color": "#AABBCC"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_settings(value)

    def test_error_body_cannot_become_fbx(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "response.fbx"
            file.write_bytes(b"<html>Session expired</html>")
            with self.assertRaisesRegex(BlenderError, "binary FBX"):
                validate_fbx(file)

    def test_two_shapes_and_two_actions_on_the_saved_rig(self):
        try:
            executable = blender_executable()
        except BlenderError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            first = build_stickman("Pebble", {"limb_thickness": 0.8}, directory / "first")
            second = build_stickman("Reed", {"leg_length": 1.25, "arm_length": 1.2,
                                            "shirt_color": "#BC5128"}, directory / "second")
            self.assertEqual(validate_fbx(first["fbx_path"])["bone_count"], 22)
            self.assertEqual(validate_fbx(second["fbx_path"])["mesh_count"], 1)
            with self.assertRaisesRegex(BlenderError, "no animated bone"):
                validate_fbx(first["fbx_path"], require_animation=True)

            # Bake two known motions, then assign each imported animation-only FBX
            # to the original saved armature and measure the actual deformed mesh.
            script = directory / "roundtrip.py"
            script.write_text(ROUNDTRIP, encoding="utf-8")
            process = subprocess.run([executable, "--background", "--factory-startup",
                                      "--disable-autoexec", "--offline-mode", "--threads", "2",
                                      "--python-exit-code", "4", "--python", str(script), "--",
                                      str(directory)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, timeout=120)
            self.assertEqual(process.returncode, 0, process.stdout[-3200:])
            dimensions = json.loads((directory / "shape.json").read_text())
            self.assertGreater(dimensions[1]["height"], dimensions[0]["height"] + 0.15)
            self.assertNotEqual(dimensions[0]["shirt"], dimensions[1]["shirt"])
            for motion in ("wave", "kick"):
                result = validate_fbx(directory / (motion + ".fbx"), require_mesh=False,
                                      require_animation=True)
                self.assertEqual(result["mesh_count"], 0)
                self.assertGreater(result["frame_end"], result["frame_start"])
                self.assertIn("mixamorig:LeftHand" if motion == "wave" else "mixamorig:RightFoot",
                              result["moving_bones"])


ROUNDTRIP = '''
import bpy, json, math, sys
from pathlib import Path
from mathutils import Vector

root = Path(sys.argv[-1])
shapes = []
for character in ("first", "second"):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(filepath=str(root / character / "character.fbx"))
    mesh = next(o for o in bpy.context.scene.objects if o.type == "MESH")
    group_names = {g.index: g.name for g in mesh.vertex_groups}
    for vertex in mesh.data.vertices:
        assert abs(sum(g.weight for g in vertex.groups) - 1) < 1e-4
        assert all(group_names[g.group] in mesh.find_armature().data.bones for g in vertex.groups)
    color = bpy.data.materials["Jersey"].node_tree.nodes.get("Principled BSDF").inputs["Base Color"].default_value
    bounds = [(mesh.matrix_world @ v.co).z for v in mesh.data.vertices]
    shapes.append({"height": max(bounds) - min(bounds), "shirt": list(color)[:3]})
(root / "shape.json").write_text(json.dumps(shapes))

for motion, bone in [("wave", "LeftForeArm"), ("kick", "RightUpLeg")]:
    bpy.ops.wm.open_mainfile(filepath=str(root / "first" / "character.blend"))
    rig = next(o for o in bpy.context.scene.objects if o.type == "ARMATURE")
    joint = rig.pose.bones["mixamorig:" + bone]
    joint.rotation_mode = "XYZ"
    for frame, angle in [(1, 0), (9, 0.8), (17, 0)]:
        joint.rotation_euler.x = angle
        joint.keyframe_insert(data_path="rotation_euler", frame=frame)
    scene = bpy.context.scene
    scene.frame_start, scene.frame_end = 1, 17
    scene.render.fps = 30
    bpy.ops.export_scene.fbx(filepath=str(root / (motion + ".fbx")), object_types={"ARMATURE"},
                             add_leaf_bones=False, bake_anim=True,
                             bake_anim_use_nla_strips=False, bake_anim_use_all_actions=False)
    bpy.ops.wm.open_mainfile(filepath=str(root / "first" / "character.blend"))
    target = next(o for o in bpy.context.scene.objects if o.type == "ARMATURE")
    mesh = next(o for o in bpy.context.scene.objects if o.type == "MESH")
    bpy.ops.import_scene.fbx(filepath=str(root / (motion + ".fbx")), anim_offset=0)
    source = next(o for o in bpy.context.scene.objects if o.type == "ARMATURE" and o != target)
    data = target.animation_data_create()
    data.action = source.animation_data.action
    data.action_slot = source.animation_data.action_slot
    bpy.data.objects.remove(source, do_unlink=True)
    def coordinates(frame):
        bpy.context.scene.frame_set(frame)
        mesh_eval = mesh.evaluated_get(bpy.context.evaluated_depsgraph_get())
        return [v.co.copy() for v in mesh_eval.data.vertices]
    before, after = coordinates(1), coordinates(9)
    assert max((a - b).length for a, b in zip(before, after)) > 0.05, motion
'''
