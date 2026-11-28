"""Internal worker. Blender runs this script with factory settings, offline."""

import json
import math
from pathlib import Path
import sys

import bpy
from mathutils import Vector


def srgb(hex_color):
    values = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    return tuple(v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in values)


class Surface:
    """One skinned mesh, assembled in rest coordinates with explicit weights."""

    def __init__(self, colors):
        self.vertices = []
        self.faces = []
        self.face_materials = []
        self.weights = {}
        self.materials = []
        self.slots = {}
        for name, color in colors.items():
            material = bpy.data.materials.new(name)
            rgba = (*srgb(color), 1)
            material.diffuse_color = rgba
            if not material.use_nodes:
                material.use_nodes = True
            shader = material.node_tree.nodes.get("Principled BSDF")
            shader.inputs["Base Color"].default_value = rgba
            shader.inputs["Roughness"].default_value = 0.62
            self.slots[name] = len(self.materials)
            self.materials.append(material)

    def rings(self, center, rows, material, weight, rotation=None, sides=24):
        # Each row is a height, x radius, y radius, and optional forward offset.
        start = len(self.vertices)
        faces_start = len(self.faces)
        center = Vector(center)
        for z, rx, ry, y in rows:
            for i in range(sides):
                angle = i * math.tau / sides
                offset = Vector((rx * math.cos(angle), y + ry * math.sin(angle), z))
                point = center + (rotation @ offset if rotation else offset)
                index = len(self.vertices)
                self.vertices.append(tuple(point))
                influences = weight(point.z) if callable(weight) else {weight: 1.0}
                for bone, value in influences.items():
                    if value > 0:
                        self.weights.setdefault(bone, []).append((index, value))
        self.faces.append(tuple(reversed(range(start, start + sides))))
        for j in range(len(rows) - 1):
            lower = start + sides * j
            for i in range(sides):
                k = (i + 1) % sides
                self.faces.append((lower + i, lower + k, lower + sides + k, lower + sides + i))
        upper = start + sides * (len(rows) - 1)
        self.faces.append(tuple(range(upper, upper + sides)))
        self.face_materials.extend([self.slots[material]] * (len(self.faces) - faces_start))

    def oval(self, pos, radii, material, bone, rotation=None):
        rx, ry, rz = radii
        rows = []
        for i in range(17):
            angle = -math.pi / 2 + 0.01 + i * (math.pi - 0.02) / 16
            rows.append((rz * math.sin(angle), rx * math.cos(angle), ry * math.cos(angle), 0))
        self.rings(pos, rows, material, bone, rotation)

    def segment(self, start, end, r1, r2, material, bone):
        start, end = Vector(start), Vector(end)
        axis = end - start
        orient = axis.to_track_quat("Z", "Y")
        rows = [(-0.55 * r1, 0.36 * r1), (-0.35 * r1, 0.78 * r1), (0, r1),
                (axis.length, r2), (axis.length + 0.35 * r2, 0.78 * r2),
                (axis.length + 0.55 * r2, 0.36 * r2)]
        self.rings(start, [(z, r, r, 0) for z, r in rows], material, bone, orient)

    def finish(self, rig):
        mesh = bpy.data.meshes.new("StickmanSurface")
        mesh.from_pydata(self.vertices, [], self.faces)
        mesh.update()
        body = bpy.data.objects.new("Stickman", mesh)
        bpy.context.collection.objects.link(body)
        for material in self.materials:
            mesh.materials.append(material)
        for face, slot in zip(mesh.polygons, self.face_materials):
            face.material_index = slot
            face.use_smooth = True
        for bone, weights in self.weights.items():
            group = body.vertex_groups.new(name=bone)
            for index, weight in weights:
                group.add([index], weight, "REPLACE")
        body.parent = rig
        modifier = body.modifiers.new("Character skeleton", "ARMATURE")
        modifier.object = rig
        return body


def build(request):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    settings = request["settings"]
    radius = 0.032 * settings["limb_thickness"]
    hip = 0.1 + 0.78 * settings["leg_length"]
    knee = 0.1 + 0.39 * settings["leg_length"]
    shoulder = hip + 0.46 * settings["torso_length"]
    torso = shoulder - hip
    neck = shoulder + 0.065
    head = 0.169 * settings["head_size"]
    skull = neck + head * 0.96
    arm = settings["arm_length"]
    armature = bpy.data.armatures.new("StickmanSkeleton")
    rig = bpy.data.objects.new("Armature", armature)
    bpy.context.collection.objects.link(rig)
    bpy.context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")

    def bone(name, a, b, parent=None):
        node = armature.edit_bones.new("mixamorig:" + name)
        node.head, node.tail = a, b
        if parent:
            node.parent = armature.edit_bones["mixamorig:" + parent]
            node.use_connect = (node.head - node.parent.tail).length < 1e-5

    spine_levels = [hip, hip + 0.20 * torso, hip + 0.46 * torso, hip + 0.73 * torso,
                    shoulder, neck, skull + head * 0.94]
    names = ["Hips", "Spine", "Spine1", "Spine2", "Neck", "Head"]
    for i, name in enumerate(names):
        bone(name, (0, 0, spine_levels[i]), (0, 0, spine_levels[i + 1]), names[i - 1] if i else None)

    palettes = {"Skin": settings["body_color"], "Jersey": settings["shirt_color"],
                "Twill": settings["shorts_color"], "Ink": "#223246",
                "Canvas": "#FAEDDA", "Saffron": "#EBA447"}
    surface = Surface(palettes)

    def spine_weights(z):
        # Blend across successive spine pivots to keep the shirt attached when the torso bends.
        t = (z - hip) / torso
        pivot = (0.0, 0.28, 0.54, 0.82)
        for i in range(3):
            if t <= pivot[i + 1]:
                alpha = min(1, max(0, (t - pivot[i]) / (pivot[i + 1] - pivot[i])))
                return {"mixamorig:" + names[i]: 1 - alpha, "mixamorig:" + names[i + 1]: alpha}
        return {"mixamorig:Spine2": 1}

    def torso_profile(profile, material, skinning=spine_weights):
        surface.rings((0, 0, hip), [(z * torso, x, y, 0) for z, x, y in profile], material, skinning)

    torso_profile([(-0.15, 0.067, 0.064), (-0.08, 0.102, 0.077), (0.08, 0.104, 0.08),
                   (0.17, 0.092, 0.073)], "Twill", "mixamorig:Hips")
    torso_profile([(0.10, 0.096, 0.078), (0.14, 0.104, 0.082), (0.53, 0.097, 0.077),
                   (0.82, 0.130, 0.084), (0.91, 0.136, 0.079), (1.0, 0.115, 0.068),
                   (1.04, 0.055, 0.048)], "Jersey")
    torso_profile([(0.13, 0.1045, 0.0825), (0.152, 0.1045, 0.0825)], "Canvas")
    surface.segment((0, 0, shoulder), (0, 0, neck + head * 0.14),
                    0.043, 0.042, "Skin", "mixamorig:Neck")
    surface.oval((0, 0, shoulder + 0.014), (0.057, 0.05, 0.018), "Canvas", "mixamorig:Spine2")
    surface.oval((0, 0, skull), (head, head * 0.87, head), "Skin", "mixamorig:Head")

    # The two eyes and short raised smile read in a silent shot even at a small scale.
    for sign in (-1, 1):
        surface.oval((sign * 0.34 * head, -0.81 * head, skull + head * 0.09),
                     (head * 0.088, head * 0.049, head * 0.137), "Ink", "mixamorig:Head")
        surface.oval((sign * 0.34 * head - 0.017 * head, -0.856 * head, skull + head * 0.14),
                     (head * 0.025, head * 0.015, head * 0.030), "Canvas", "mixamorig:Head")
    smile_points = []
    for x in (-0.23, -0.13, 0, 0.13, 0.23):
        z = -0.25 + 0.78 * x * x
        y = -0.87 * math.sqrt(1 - x * x - z * z)
        smile_points.append((x * head, y * head, skull + z * head))
    for a, b in zip(smile_points, smile_points[1:]):
        surface.segment(a, b, 0.014 * head, 0.014 * head, "Ink", "mixamorig:Head")

    for side, sign in (("Left", 1), ("Right", -1)):
        def pt(x, y, z):
            return Vector((sign * x, y, z))

        upper_arm = pt(0.132, 0, shoulder - 0.014)
        elbow = pt(0.132 + 0.235 * arm, 0, shoulder - 0.014)
        wrist = pt(0.132 + 0.455 * arm, 0, shoulder - 0.014)
        palm = pt(0.132 + 0.517 * arm, -0.003, shoulder - 0.014)
        thigh = pt(0.060, 0, hip)
        shin = pt(0.084, -0.012, knee)
        ankle = pt(0.097, 0, 0.092)
        toe = pt(0.097, -0.103, 0.047)
        toe_end = pt(0.097, -0.152, 0.043)
        bones = [("Shoulder", (0, 0, shoulder), upper_arm, "Spine2"),
                 ("Arm", upper_arm, elbow, side + "Shoulder"),
                 ("ForeArm", elbow, wrist, side + "Arm"), ("Hand", wrist, palm, side + "ForeArm"),
                 ("UpLeg", thigh, shin, "Hips"), ("Leg", shin, ankle, side + "UpLeg"),
                 ("Foot", ankle, toe, side + "Leg"), ("ToeBase", toe, toe_end, side + "Foot")]
        for short, start, end, parent in bones:
            bone(side + short, start, end, parent)

        prefix = "mixamorig:" + side
        surface.segment(upper_arm, elbow, radius, radius * 0.84, "Skin", prefix + "Arm")
        surface.segment(elbow, wrist, radius * 0.86, radius * 0.72, "Skin", prefix + "ForeArm")
        sleeve = upper_arm.lerp(elbow, 0.34)
        surface.segment(upper_arm, sleeve, radius * 1.65, radius * 1.43, "Jersey", prefix + "Arm")
        surface.segment(sleeve, sleeve.lerp(elbow, 0.022), radius * 1.43, radius * 1.43,
                        "Canvas", prefix + "Arm")
        surface.oval(palm, (0.057, 0.040, 0.029), "Skin", prefix + "Hand")
        surface.oval(wrist.lerp(palm, 0.77) + Vector((0, -0.026, -0.012)),
                     (0.031, 0.025, 0.022), "Skin", prefix + "Hand")
        surface.segment(thigh, shin, radius * 1.1, radius, "Skin", prefix + "UpLeg")
        surface.segment(shin, ankle, radius, radius * 0.78, "Skin", prefix + "Leg")
        surface.segment(thigh, thigh.lerp(shin, 0.29), radius * 1.81, radius * 1.57,
                        "Twill", prefix + "UpLeg")
        surface.segment(ankle, ankle.lerp(shin, 0.115), radius * 0.94, radius * 1.04,
                        "Canvas", prefix + "Leg")
        shoe = (ankle.x, 0, 0)
        surface.rings(shoe, [(0.011, 0.054, 0.106, -0.045), (0.018, 0.062, 0.114, -0.045),
                             (0.035, 0.062, 0.114, -0.045)], "Ink", prefix + "Foot")
        surface.rings(shoe, [(0.034, 0.062, 0.114, -0.045), (0.05, 0.061, 0.112, -0.045),
                             (0.082, 0.056, 0.096, -0.038), (0.109, 0.042, 0.058, -0.009)],
                      "Canvas", prefix + "Foot")
        surface.oval((ankle.x, -0.055, 0.095), (0.035, 0.025, 0.012), "Saffron", prefix + "Foot")

    bpy.ops.object.mode_set(mode="OBJECT")
    body = surface.finish(rig)
    rig["character_name"] = request["name"]
    rig["template_version"] = request["version"]
    rig["template_settings"] = json.dumps(settings, sort_keys=True)
    body.select_set(True)
    bpy.context.view_layer.update()
    directory = Path(request["directory"])
    bpy.ops.wm.save_as_mainfile(filepath=str(directory / "character.blend"))
    bpy.ops.export_scene.fbx(filepath=str(directory / "character.fbx"), use_selection=True,
                             object_types={"MESH", "ARMATURE"}, add_leaf_bones=False,
                             bake_anim=False, use_custom_props=True, axis_forward="-Z", axis_up="Y")
    return {"name": request["name"], "version": request["version"], "settings": settings,
            "bone_count": len(armature.bones), "mesh_count": 1, "vertex_count": len(body.data.vertices)}


def validate(request):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    if bpy.ops.import_scene.fbx(filepath=request["path"], use_image_search=False, anim_offset=0.0) != {"FINISHED"}:
        raise ValueError("Blender could not import this FBX.")
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH" and len(o.data.vertices)]
    rigs = [o for o in bpy.context.scene.objects if o.type == "ARMATURE" and len(o.pose.bones)]
    if not rigs:
        raise ValueError("The FBX has no armature with bones.")
    if request["require_mesh"] and not any(m.find_armature() in rigs for m in meshes):
        raise ValueError("The FBX has no mesh bound to its skeleton.")
    if any(not all(math.isfinite(v) for v in vertex.co) for mesh in meshes for vertex in mesh.data.vertices):
        raise ValueError("The FBX has non-finite vertex positions.")
    actions = [rig.animation_data.action for rig in rigs if rig.animation_data and rig.animation_data.action]
    frames = [tuple(action.frame_range) for action in actions]
    low = math.floor(min(a for a, _ in frames)) if frames else 0
    high = math.ceil(max(b for _, b in frames)) if frames else 0
    scene = bpy.context.scene

    def pose(frame):
        scene.frame_set(frame)
        matrices = {(rig.name, bone.name): tuple(x for row in bone.matrix for x in row)
                    for rig in rigs for bone in rig.pose.bones}
        if any(not all(math.isfinite(x) for x in values) for values in matrices.values()):
            raise ValueError("The FBX has non-finite bone transforms.")
        return matrices

    first = pose(low)
    moving = set()
    # A cycle can have identical first and last poses. Inspect interior frames too.
    if actions and high > low:
        step = max(1, (high - low) // 24)
        samples = set(range(low + 1, high + 1, step)) | {high}
        for frame in sorted(samples):
            changed = pose(frame)
            moving.update(key[1] for key, values in changed.items()
                          if any(abs(x - y) > 1e-5 for x, y in zip(values, first[key])))
        if request["require_animation"] and not moving:
            for frame in range(low + 1, high):
                if frame in samples:
                    continue
                changed = pose(frame)
                moving.update(key[1] for key, values in changed.items()
                              if any(abs(x - y) > 1e-5 for x, y in zip(values, first[key])))
                if moving:
                    break
    if request["require_animation"] and not moving:
        raise ValueError("The FBX contains no animated bone movement.")
    materials = sorted({mat.name for mesh in meshes for mat in mesh.data.materials if mat})
    return {"mesh_count": len(meshes), "bone_count": sum(len(r.pose.bones) for r in rigs),
            "frame_start": low, "frame_end": high, "fps": scene.render.fps / scene.render.fps_base,
            "moving_bones": sorted(moving), "materials": materials}


if __name__ == "__main__":
    payload, destination = sys.argv[sys.argv.index("--") + 1:]
    try:
        request = json.loads(Path(payload).read_text(encoding="utf-8"))
        result = {"build": build, "validate": validate}[request["operation"]](request)
    except Exception as exc:
        Path(destination).write_text(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), encoding="utf-8")
        raise
    Path(destination).write_text(json.dumps(result), encoding="utf-8")
