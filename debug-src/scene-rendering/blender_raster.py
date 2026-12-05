"""Feed evaluated artist geometry and existing model/controller data to FX raster execution."""
from dataclasses import dataclass
from functools import partial
import math
from pathlib import Path
import re
from types import SimpleNamespace

import bpy
import numpy as np

from ...fx.annotations import fx_annotation
from ...fx.dds import load_float_dds
from ...fx.errors import FxUnsupported
from ...fx.execution_plan import fx_script_inputs
from ...fx.interp.numpy_backend import FxNumpyBackend
from ...fx.params import fx_vs_globals
from ...fx.semantics import FxSceneState,fx_classify_global,fx_lh_look
from ...fx.techniques import fx_technique_pass_type,fx_technique_subset,fx_subset_matches
from ...fx.textures import FxImage,native_anisotropy_enabled
from ...fx.types import fx_resolve_type,fx_count
from ...fx.volume import load_dds_volume
from ...xfile.model import UNASSIGNED_X_MATERIAL
from ..control_values import mme_eval_prop
from .compiler import ModelInputs,is_mmd_material,has_sphere_map
from .controllers import AbsentMorph,DriverSource,DriverExpression,resolve
from .material_morphs import MaterialMorphs,model_root
from .native_capture import optional_accessory_morphs, optional_raster_controllers
from .scene_inputs import light_world_direction
from .render_execution import GeometryStream
from .targets import ORIGINAL,TOKEN
from .vertex import VERTEX_OWNER
from ...accessories.materials import X_MATERIAL,X_BASE_TEXTURE


SWAP=np.eye(4)[[0,2,1,3]]
# Native MMD 9.32 PROJECTION readout: q=1.0000100135803223 and
# r=-1.0000100135803223 in float32, represented by near=1 / far=100000.
# Keep the generic converter's older projection defaults independent.
MMD_RASTER_NEAR=1.0
MMD_RASTER_FAR=100000.0
CLEAR_SELF_SHADOW = FxImage(np.ones((1,1,4), dtype=np.float32), 'Clear self shadow')


def read_source(source,depsgraph):
    """Read the same native RNA sources used by the node converter's drivers."""
    if isinstance(source,(float,int)):return float(source)
    if isinstance(source,DriverExpression):
        values={name:read_source(value,depsgraph) for name,value in source.sources}
        return float(eval(source.expression,{'__builtins__':{}},values))
    if not isinstance(source,DriverSource):raise FxUnsupported('Unknown numeric controller source.')
    obj=source.id.evaluated_get(depsgraph)
    if source.axis:
        if source.bone:
            matrix=obj.pose.bones[source.bone].matrix
            if source.space=='WORLD_SPACE':matrix=obj.matrix_world @ matrix
        else:
            matrix=(obj.matrix_world if source.space=='WORLD_SPACE' else
                    obj.matrix_basis if source.space=='TRANSFORM_SPACE' else obj.matrix_local)
        if source.transform=='SCALE':value=matrix.to_scale()
        elif source.transform=='ROT':value=matrix.to_euler(getattr(source,'rotation_mode','XYZ'))
        else:value=matrix.translation
        return float(value['XYZ'.index(source.axis)])*source.scale
    property_path = re.fullmatch(r'\["([^"]+)"\]', source.path)
    if property_path and source.index is None and property_path[1] in source.id:
        return mme_eval_prop(source.id, depsgraph, property_path[1]) * source.scale
    try:value=obj.path_resolve(source.path)
    except ValueError:
        # RNA driver array paths index matrix columns. Python's Matrix indexing
        # indexes rows, and path_resolve does not accept a partial matrix path.
        match=re.search(r'\[(\d+)\]$',source.path)
        if not match:raise
        base=obj.path_resolve(source.path[:match.start()]);index=int(match.group(1))
        value=base.col[index] if hasattr(base,'col') else base[index]
    if source.index is not None:value=value[source.index]
    return float(value)*source.scale


def encoded_image(image, *, native_upload=False, material_texture=False):
    if image is None:return None
    width,height=image.size
    if not width or not height:
        path = bpy.path.abspath(image.filepath, library=image.library) if image.filepath else None
        detail = f' Source file: {path}' if path else ''
        raise FxUnsupported(f'Image {image.name!r} has no readable pixels.{detail}')
    pixels=np.empty(width*height*4,dtype=np.float32);image.pixels.foreach_get(pixels)
    texture = FxImage(pixels.reshape(height,width,4)[::-1].copy(),image.name)
    if native_upload and Path(image.filepath).suffix.lower() == '.png' and not image.is_float:
        return texture.d3dx_png_upload(material_texture=material_texture)
    return texture


class NumericMaterial:
    def __init__(self,obj,material,program,technique,depsgraph):
        self.obj,self.material,self.program=obj,material,program
        self.analysis=SimpleNamespace(technique=technique)
        self.mmd_shading=is_mmd_material(material)
        self.backend=FxNumpyBackend(np.float32);self.depsgraph=depsgraph
        self.material_morphs=MaterialMorphs(self) if self.mmd_shading else None
        self.image_cache={}

    def driven(self,name,source):return read_source(source,self.depsgraph)

    def sample_image(self,image,u,v,interpolation,extension):
        if image not in self.image_cache:self.image_cache[image]=encoded_image(image)
        address={'EXTEND':'CLAMP','REPEAT':'WRAP','MIRROR':'MIRROR'}[extension]
        return self.image_cache[image].sample(u,v,interpolation=='Closest',address,np.float32)

    def material_values(self,semantic,count):
        if self.material is None and semantic == 'DIFFUSE':
            return [1.0] * count
        if not self.mmd_shading and self.material and self.material.node_tree:
            # The existing plain-X importer stores the source diffuse in its
            # Principled inputs, not Material.diffuse_color's viewport swatch.
            principled=next((node for node in self.material.node_tree.nodes if node.type=='BSDF_PRINCIPLED'),None)
            if principled:
                diffuse=list(principled.inputs['Base Color'].default_value[:3])+[principled.inputs['Alpha'].default_value]
                source=self.material.get(X_MATERIAL)
                if source is not None and source.get('unassigned') and np.allclose(
                    diffuse, UNASSIGNED_X_MATERIAL.diffuse, rtol=0, atol=1e-7,
                ):
                    diffuse = [0.5, 0.5, 0.5, 0.0]
                if semantic=='DIFFUSE':return diffuse[:count]
                if source is not None:
                    values={'AMBIENT':diffuse[:3]+[1], 'SPECULAR':list(source.get('specular', (0.,)*3))+[1],
                            'SPECULARPOWER':[source.get('power', 0.)],
                            'EMISSIVE':list(source.get('emissive', (0.,)*3))+[1],
                            'TOONCOLOR':[1]*4,'EDGECOLOR':[0,0,0,1]}
                    if semantic in values:return values[semantic][:count]
        return ModelInputs.material_values(self,semantic,count)


@dataclass(frozen=True)
class SelfShadowCamera:
    mode: int
    view: np.ndarray
    projection: np.ndarray
    ray: np.ndarray


def self_shadow_matrices(eye, forward, ray, mode, distance):
    axis = np.linalg.norm(ray)
    if not axis or np.linalg.norm(np.cross(forward, ray)) <= axis * 1e-8:
        raise FxUnsupported('Self shadows need a light direction separate from the camera viewing axis.')
    alignment = min(1.0, abs(np.dot(forward, ray) / (np.linalg.norm(forward) * axis)))
    view = fx_lh_look(eye - 50 * ray, ray, forward)
    extent = (10000 - distance) * 1e-5
    angled = max(0.0, alignment - .8)
    scale = extent * (1 + mode * max(0.0, 1 - 10 * angled))
    edge = max(1 - alignment, 1 - 9 * angled)
    warp = scale * edge * (.5 if mode == 1 and alignment <= .9 else 1)
    projection = np.array([[scale, 0, 0, 0], [0, scale, .5 * warp, warp],
                           [0, 0, .15 * extent, 0], [0, -edge, 0, 1]])
    return SelfShadowCamera(mode, view, projection, ray)


def _world_light_ray(evaluated_light):
    return np.array(light_world_direction(evaluated_light))[[0,2,1]]


def make_self_shadow_camera(scene, units, light, mode, distance):
    import mathutils

    if scene.camera is None:
        raise FxUnsupported('Self shadows need a source camera.')
    depsgraph = bpy.context.evaluated_depsgraph_get()
    camera = scene.camera.evaluated_get(depsgraph)
    matrix = camera.matrix_world
    eye = np.array(matrix.translation)[[0,2,1]] / units
    forward = np.array(matrix.to_quaternion() @ mathutils.Vector((0,0,-1)))[[0,2,1]]
    ray = _world_light_ray(light.evaluated_get(depsgraph)) if light else FxSceneState().light_dir
    return self_shadow_matrices(eye, forward, ray, mode, distance)


class BlenderRasterState(FxSceneState):
    ground_shadow_brightness = None
    self_shadow_camera = None
    self_shadow_image = None

    def eg_color(self):
        """Legacy MMD draw color exposed by MME to a bare float4 EgColor."""
        inputs = self.numeric_material
        material = inputs.material
        if inputs.mmd_shading and fx_technique_pass_type(inputs.analysis.technique, self.program) == 'edge':
            return inputs.material_values('EDGECOLOR', 4)

        diffuse = inputs.material_values('DIFFUSE', 4)
        alpha = diffuse[3]
        accessory = material is not None and X_MATERIAL in material
        if inputs.mmd_shading or accessory:
            ambient = inputs.material_values('AMBIENT', 3)
            emissive = inputs.material_values('EMISSIVE', 3)
        else:
            ambient, emissive = diffuse[:3], (0.0, 0.0, 0.0)
        if accessory and self.accessory_owner is not None and 'mme_tr' in self.accessory_owner:
            alpha *= mme_eval_prop(self.accessory_owner, inputs.depsgraph, 'mme_tr')
        light = self.values(('light_color', 'AMBIENT'), None)[:3]
        color = np.asarray(ambient, dtype=np.float32) * np.asarray(light, dtype=np.float32)
        return [*(color + np.asarray(emissive, dtype=np.float32)), alpha]

    def light_matrices(self):
        camera = self.self_shadow_camera
        return (camera.view, camera.projection) if camera else super().light_matrices()

    def project_ground_shadow(self, world_ray, brightness):
        if not world_ray[1]:
            raise FxUnsupported('Ground shadows need a light direction with a vertical component.')
        # Native MME projects along the world light ray onto Y=0.1 MMD units.
        projector = np.eye(4)
        projector[1] = [-world_ray[0]/world_ray[1], 0, -world_ray[2]/world_ray[1], 0]
        projector[3, 1] = .1
        self.world = self.world @ projector
        self.ground_shadow_brightness = brightness

    def values(self,source,g):
        if self.self_shadow_camera is not None and source == ('position', 'light'):
            return [*(-self.self_shadow_camera.ray), 1.0]
        if self.ground_shadow_brightness is not None:
            if source == ('material', 'GROUNDSHADOWCOLOR'):
                # Use the renderer's calibrated ground tint and opacity.
                tint = np.asarray(self.light_color) * (255/256 * self.ground_shadow_brightness)
                return [*tint, .65]
            if source == ('light_color', 'AMBIENT'):
                # The shadow pass scales the native byte light by brightness / 256.
                color = np.asarray(self.light_color) * (255/256 * self.ground_shadow_brightness)
                return [*color, 1.0]
            if source == ('material', 'AMBIENT'):
                return [1.0, 1.0, 1.0, 1.0]
            if source == ('material', 'EMISSIVE'):
                return [0.0, 0.0, 0.0, 1.0]
        if source[0] == 'light_color':
            material = self.numeric_material.material
            accessory = material is not None and X_MATERIAL in material
            if source[1] == 'DIFFUSE' and accessory:
                return [1.0] * 4
            if source[1] == 'SPECULAR' and (accessory or self.numeric_material.mmd_shading):
                # Native X and PMX captures both use light panel bytes divided by 256.
                return [*(np.asarray(self.light_color) * (255/256)), 1.0]
            if source[1] == 'AMBIENT' and accessory:
                return [*(np.asarray(self.light_color) * (255/256) - .3), 1.0]
        if source[0]=='material':
            return list(self.numeric_material.material_values(source[1],fx_count(fx_resolve_type(g.type,self.program)[1])))
        return super().values(source,g)


@dataclass
class EvaluatedStream:
    geometry: GeometryStream
    materials: tuple
    subsets: object
    world: object
    data_units: float
    edge_weights: object = None

    def subset(self, index):
        triangles = self.geometry.triangles[self.subsets == index]
        if len(triangles) == len(self.geometry.triangles):
            return self.geometry
        corners, indices = np.unique(triangles.reshape(-1), return_inverse=True)
        return GeometryStream({name: values[corners] for name, values in self.geometry.inputs.items()},
                              indices.reshape(-1, 3))

    def outline(self, index, state, width, *, model_space=False):
        stream = self.subset(index)
        position = stream.inputs['POSITION0']
        normal = stream.inputs['NORMAL0']
        if self.edge_weights is not None:
            width = width * self.edge_weights[stream.inputs['_INDEX']]
        if model_space:
            expanded = position.copy()
            expanded[:, :3] += normal * width
            return GeometryStream({**stream.inputs, 'POSITION0': expanded}, stream.triangles)
        transform = state.world @ state.view @ state.proj
        clip = position @ transform
        viewport = np.asarray(state.viewport)
        direction = (normal @ transform[:3, :2]) * viewport
        length = np.linalg.norm(direction, axis=-1, keepdims=True)
        direction = np.divide(direction, length, out=np.zeros_like(direction), where=length > 1e-12)
        offset = np.zeros_like(clip)
        offset[:, :2] = direction * width * (2 / viewport) * clip[:, 3:]
        expanded = position + offset @ np.linalg.inv(transform)
        return GeometryStream({**stream.inputs, 'POSITION0': expanded.astype(np.float32)}, stream.triangles)


def mmd_outline_scale(scene, obj, data_units, viewport):
    """Compute the host's model-space outline displacement at scale one."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    camera = scene.camera.evaluated_get(depsgraph)
    anchor = obj.evaluated_get(depsgraph).matrix_world.translation
    armature = obj.find_armature()
    if armature is not None:
        armature = armature.evaluated_get(depsgraph)
        bones = armature.pose.bones
        if bones:
            original_index = min(1, len(bones) - 1)
            bone = next((bone for bone in bones if getattr(getattr(bone, 'mmd_bone', None), 'bone_id', -1)
                         == original_index), bones[original_index])
            anchor = armature.matrix_world @ bone.head
    if camera.data.type == 'PERSP':
        projection = camera.calc_matrix_camera(depsgraph, x=viewport[0], y=viewport[1])
        angle = 2 * math.atan(1 / projection[1][1])
    else:
        angle = camera.data.angle_y
    distance = (camera.matrix_world.translation - anchor).length / data_units
    return distance * (1 + .6 * math.degrees(angle)) * .000045


def _corner_uv(mesh, layer):
    uv = np.empty(len(mesh.loops) * 2, dtype=np.float32)
    layer.data.foreach_get("uv", uv)
    uv = uv.reshape(-1, 2)
    uv[:, 1] = 1 - uv[:, 1]
    return uv


def _raster_uvs(mesh, mmd_model):
    layers = mesh.uv_layers
    if not mmd_model:
        for index, layer in enumerate(layers):
            yield f"TEXCOORD{index}", _corner_uv(mesh, layer)
        return
    extra_names = ("UV1", "UV2", "UV3", "UV4")
    # MMD Tools stores the optional ZW pair in a separate layer and omits
    # that layer when the entire authored pair is zero.
    reserved = set(extra_names) | {"_" + name for name in extra_names}
    ordinary = [layer for layer in layers if layer.name not in reserved]
    base = layers.get("UVMap") or (ordinary[0] if ordinary else None)
    if base is not None:
        yield "TEXCOORD0", _corner_uv(mesh, base)
    for index, name in enumerate(extra_names, 1):
        layer = layers.get(name)
        if layer is None:
            continue
        uv = _corner_uv(mesh, layer)
        companion = layers.get("_" + name)
        zw = _corner_uv(mesh, companion) if companion is not None else np.zeros_like(uv)
        yield f"TEXCOORD{index}", np.column_stack((uv, zw))
    for index, layer in enumerate((layer for layer in ordinary if layer != base), 5):
        yield f"TEXCOORD{index}", _corner_uv(mesh, layer)


def snapshot_geometry(scene,obj,units=.08, *, include_edge_weights=False):
    """Evaluate a temporary draw copy; never disable or rewrite source modifiers.

    The stream is per corner, preserving UV seams, split normals and material
    indices after arbitrary artist modifiers/topology. It is removed immediately
    after extraction; the original object/data/rig/material graph stays intact.
    """
    clone=obj.copy();clone.name='MME raster input copy'
    scene.collection.objects.link(clone)
    try:
        for modifier in list(clone.modifiers):
            if modifier.type=='NODES' and modifier.node_group and (modifier.node_group.get(TOKEN) or modifier.node_group.get(VERTEX_OWNER)):
                clone.modifiers.remove(modifier)
        depsgraph=bpy.context.evaluated_depsgraph_get();depsgraph.update()
        evaluated=clone.evaluated_get(depsgraph);mesh=evaluated.to_mesh()
        try:
            mesh.calc_loop_triangles()
            data_units=units if model_root(obj) else 1.0
            points=np.empty(len(mesh.vertices)*3,dtype=np.float32);mesh.vertices.foreach_get('co',points)
            points=points.reshape(-1,3)[:,[0,2,1]]/data_units
            corners=np.empty(len(mesh.loops),dtype=np.int32);mesh.loops.foreach_get('vertex_index',corners)
            inputs={'POSITION0':np.column_stack([points[corners],np.ones(len(corners),dtype=np.float32)]),
                    '_INDEX':corners[:,None], 'INDEX':corners[:,None]}
            normals=np.empty(len(mesh.corner_normals)*3,dtype=np.float32);mesh.corner_normals.foreach_get('vector',normals)
            inputs['NORMAL0']=normals.reshape(-1,3)[:,[0,2,1]]
            inputs.update(_raster_uvs(mesh, model_root(obj) is not None))
            color=mesh.color_attributes.active_color
            if color:
                pixels=np.empty(len(color.data)*4,dtype=np.float32);color.data.foreach_get('color',pixels);pixels=pixels.reshape(-1,4)
                inputs['COLOR0']=pixels[corners] if color.domain=='POINT' else pixels
            # Reversing Blender's handedness restores the original MMD winding.
            triangles=np.array([triangle.loops for triangle in mesh.loop_triangles],dtype=np.int32).reshape(-1,3)[:,[0,2,1]]
            subsets=np.array([triangle.material_index for triangle in mesh.loop_triangles],dtype=np.int32)
            materials=tuple(slot.material.get(ORIGINAL,slot.material) if slot.material else None
                            for slot in obj.material_slots) or (None,)
            weights = None
            if include_edge_weights and (group := evaluated.vertex_groups.get('mmd_edge_scale')) is not None:
                weights = np.fromiter((next((g.weight for g in vertex.groups if g.group == group.index), 1.)
                                       for vertex in mesh.vertices), dtype=np.float32, count=len(mesh.vertices))
            return EvaluatedStream(GeometryStream(inputs,triangles),materials,subsets,
                                   np.array(evaluated.matrix_world),data_units,weights)
        finally:evaluated.to_mesh_clear()
    finally:bpy.data.objects.remove(clone,do_unlink=True)


def make_state(scene,obj,stream,slot,program,units=.08,owner=None,bindings=None,light=None,
               pass_types=('object','object_ss'),self_object=None,*,ground_shadow_brightness=None,
               self_shadow_camera=None,self_shadow_image=None,default_accessory_lighting=False):
    depsgraph=bpy.context.evaluated_depsgraph_get()
    state=BlenderRasterState();state.program=program;state.control_bindings={}
    state.accessory_owner = self_object if self_object is not None else obj
    material=stream.materials[slot]
    nodes=material.node_tree.nodes if material and material.node_tree else ()
    base=nodes.get('mmd_base_tex') if nodes else None
    if not base:
        candidates=[node for node in nodes if node.get(X_BASE_TEXTURE)]
        if len(candidates)>1:raise FxUnsupported('The X material has multiple tagged base textures.')
        base=candidates[0] if candidates else None
    image=base.image if base else None
    flags=dict(UseTexture=image is not None,UseSphereMap=has_sphere_map(material),UseToon=is_mmd_material(material))
    flags['UseAccessoryLighting'] = default_accessory_lighting
    technique=next((t for role in pass_types for t in program.techniques
                    if fx_technique_pass_type(t,program)==role and fx_subset_matches(fx_technique_subset(t,program),slot)
                    and all(fx_annotation(t,key,program,value)==value for key,value in flags.items())),None)
    if technique is None:
        if ground_shadow_brightness is not None or pass_types in (('zplot',), ('edge',)):
            return None
        raise FxUnsupported(f'No matching raster technique for material {slot}.')
    state.numeric_material=NumericMaterial(obj,material,program,technique,depsgraph)
    world=SWAP @ stream.world @ SWAP
    world[:3,:3]*=stream.data_units/units;world[:3,3]/=units
    state.world=world.T
    camera=scene.camera
    if camera is None:raise FxUnsupported('Raster execution needs a source camera.')
    camera=camera.evaluated_get(depsgraph)
    view=np.diag([1,1,-1,1]) @ np.linalg.inv(np.array(camera.matrix_world)) @ SWAP
    view[:3,3]/=units;state.view=view.T
    width=scene.render.resolution_x*scene.render.resolution_percentage/100
    height=scene.render.resolution_y*scene.render.resolution_percentage/100
    projection=np.array(camera.calc_matrix_camera(depsgraph,x=int(width),y=int(height)))
    near,far=MMD_RASTER_NEAR,MMD_RASTER_FAR
    state.proj=np.zeros((4,4));state.proj[0,0]=projection[0,0];state.proj[1,1]=projection[1,1]
    if camera.data.type=='ORTHO':
        state.proj[0,0]*=units;state.proj[1,1]*=units
        state.proj[2,2]=1/(far-near);state.proj[3,2]=-near/(far-near);state.proj[3,3]=1
        state.proj[3,:2]=projection[:2,3]
    elif camera.data.type=='PERSP':
        state.proj[2,2]=far/(far-near);state.proj[3,2]=-near*far/(far-near);state.proj[2,3]=1
        state.proj[2,:2]=-projection[:2,2]
    else:raise FxUnsupported('Raster execution needs a perspective or orthographic camera.')
    state.camera_pos=np.array(camera.matrix_world.translation)[[0,2,1]]/units
    state.camera_dir=np.array((camera.matrix_world.to_quaternion() @ __import__('mathutils').Vector((0,0,-1))))[[0,2,1]]
    state.time=scene.frame_current*scene.render.fps_base/scene.render.fps
    state.elapsed=scene.render.fps_base/scene.render.fps;state.viewport=(width,height)
    mmd=getattr(material,'mmd_material',None)
    state.material['texture']=bpy.path.abspath(image.filepath) if image else ''
    state.material['accessory_lighting'] = not flags['UseToon'] and material is not None and X_MATERIAL in material
    state.native_extra_uv_defaults = flags['UseToon'] or state.material['accessory_lighting']
    state.flags.update(use_toon=flags['UseToon'],use_spheremap=flags['UseSphereMap'],
                       spadd=flags['UseSphereMap'] and int(mmd.sphere_texture_type)==2,
                       use_subtexture=flags['UseSphereMap'] and int(mmd.sphere_texture_type)==3,
                       parthf=camera.data.type=='PERSP',use_selfshadow=False)
    referenced=fx_vs_globals(program,technique.passes,stages=('vs','ps'),
                             global_names=fx_script_inputs(program, technique))
    world_shading=any(g.name in referenced and fx_classify_global(g,program)==('matrix','WORLD','','camera') for g in program.globals.values())
    ray = state.light_dir
    if light:
        evaluated_light = light.evaluated_get(depsgraph)
        ray=_world_light_ray(evaluated_light)
        state.light_dir=ray if world_shading else np.linalg.inv(state.world[:3,:3].T) @ ray
        if light.type=='LIGHT':state.light_color=np.array(evaluated_light.data.color)
    state.material['world_light_ray'] = ray
    if ground_shadow_brightness is not None:
        state.project_ground_shadow(ray, ground_shadow_brightness)
    role = fx_technique_pass_type(technique, program)
    if self_shadow_camera is not None and role in ('zplot', 'object_ss'):
        state.self_shadow_camera = self_shadow_camera
        state.flags['parthf'] = self_shadow_camera.mode == 2
        if role == 'object_ss':
            receives = mmd.enabled_self_shadow
            state.self_shadow_image = self_shadow_image if receives else CLEAR_SELF_SHADOW
            state.flags['use_selfshadow'] = receives
    optional_objects = optional_raster_controllers(program)
    optional_morphs = optional_accessory_morphs(program)
    for g in program.globals.values():
        source=fx_classify_global(g,program)
        if g.name not in referenced or not source or source[0]!='control':continue
        t=fx_resolve_type(g.type,program)
        _target,sources=resolve(scene,self_object if self_object is not None else obj,source[1],source[2],fx_count(t[1]),bindings or {},units,
                                base=t[0],dims=t[1],offscreen_owner=owner,optional_object=source[1] in optional_objects,
                                optional_accessory_morph=source[1].casefold() == '(self)' and source[2] in optional_morphs)
        state.controls[g.name]=[read_source(value,depsgraph) for value in sources]
        state.control_bindings[g.name]=dict(requested_object=source[1],requested_item=source[2],
                                           object=_target.name if _target is not None else None)
        if isinstance(sources[0], AbsentMorph):
            state.control_bindings[g.name]['fallback'] = 'absent-morph'
        elif _target is None and source[1] in optional_objects:
            state.control_bindings[g.name]['fallback'] = 'absent-optional-object'
    decoded = {}

    def decode(source, material_texture=False):
        key = (source, material_texture)
        if key not in decoded:
            decoded[key] = encoded_image(source, native_upload=True, material_texture=material_texture)
        return decoded[key]

    images={}
    material_image = partial(decode, image, material_texture=True) if image else None
    state.material['image'] = material_image
    toon = nodes.get('mmd_toon_tex') if nodes and flags['UseToon'] else None
    if toon and toon.image:
        state.material['toon_image'] = partial(decode, toon.image)
    for g in program.globals.values():
        node_name={'MATERIALTEXTURE':'mmd_base_tex','MATERIALSPHEREMAP':'mmd_sphere_tex','MATERIALTOONTEXTURE':'mmd_toon_tex'}.get(g.semantic)
        node=nodes.get(node_name) if node_name and nodes else None
        if g.semantic=='MATERIALTEXTURE' and material_image:
            images[g.name]=material_image
        elif node and node.image:images[g.name]=partial(decode, node.image)
    return state,images,technique


def texture_loader(path, *, material_texture=False):
    if Path(path).suffix.lower() == '.dds':
        volume = load_dds_volume(path)
        if volume is not None:
            return volume
        float_texture = load_float_dds(path)
        if float_texture is not None:
            return float_texture
    if (not material_texture and Path(path).suffix.lower() in ('.jpg', '.jpeg', '.bmp')
            and native_anisotropy_enabled()):
        from ...fx.d3d9_device import image_levels

        try:
            format_name, levels = image_levels(path)
        except (OSError, RuntimeError, ValueError):
            # Use Blender's decoder when the native upload is unavailable.
            pass
        else:
            image = FxImage(levels[0], Path(path).name, mip_levels=len(levels), d3d9_format=format_name)
            image.mips.extend(FxImage(pixels, image.path) for pixels in levels[1:])
            return image
    image=bpy.data.images.load(path,check_existing=False)
    try:return encoded_image(image, native_upload=True, material_texture=material_texture)
    finally:bpy.data.images.remove(image)
