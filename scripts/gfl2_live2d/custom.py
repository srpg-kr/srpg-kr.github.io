"""Export a local CustomLive2d prefab and its baked mesh tracks for the viewer."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import struct

from .unity import UnityReader


def pack(vertices):
    points = [round(point[k] * 10000) for point in vertices for k in ('x', 'y')]
    return base64.b64encode(struct.pack(f'<{len(points)}h', *points)).decode('ascii')


def track(source, meshes, kind):
    names = source.get('DrawableNameIndex', source.get('DrawableNames'))
    tracks = []
    for name, curve in zip(names, source['DrawableFrameDataList'], strict=True):
        frames = curve['FrameDatas']
        if not frames:
            continue
        mesh = meshes[name]
        pool = curve['VertexPool']
        blocks = []
        for block in pool['Blocks']:
            vertices = block['Vertices']
            if len(vertices) != mesh['count']:
                raise ValueError(f'{name}: vertex count changed {len(vertices)} != {mesh["count"]}')
            blocks.append(pack(vertices))
        idx = pool['FrameVertexIndices']
        if len(frames) != len(idx) or any(i < -1 or i >= len(blocks) for i in idx):
            raise ValueError(f'{name}: invalid animation indices {idx[:5]} ({len(blocks)})')
        entry = dict(mesh=mesh['index'], blocks=blocks, frames=idx)
        if kind != 'eyes':
            entry['opacity'] = [round(x['Opacity'], 4) for x in frames]
        if kind in ('expression', 'motion'):
            entry['order'] = [x['RenderOrder'] for x in frames]
        tracks.append(entry)
    return tracks


class PrefabIndex:
    """Match the catalog texture to a prefab by CAB dependency and exact object identity."""

    def __init__(self, root: Path):
        self.root = root
        self.cabs = {}
        self.dependents = {}
        self.loaded = {}
        with (root / 'bundle-index.jsonl').open(encoding='utf8') as stream:
            next(stream)
            for line in stream:
                row = json.loads(line)
                for cab in row['Cabs'] or []:
                    self.cabs[cab['Key'].lower()] = row['Name']
                    for key in cab['Value']['Dependencies'] or []:
                        self.dependents.setdefault(key.lower(), set()).add(row['Name'])

    def find(self, name, texture, reader):
        matches = []
        for bundle in self.dependents.get(reader.cab_name(texture.source), ()):
            if bundle not in self.loaded:
                self.loaded[bundle] = list(read_prefab(self.root, bundle, self.cabs))
            for model, data, path, path_id in self.loaded[bundle]:
                if (name, texture.source, texture.path_id) == (model, path, path_id):
                    matches.append((bundle, data))
        if len(matches) > 1:
            raise ValueError(f'Ambiguous custom prefab for {name}')
        return matches[0] if matches else None


def read_prefab(root, bundle, cabs):
    folder = root / 'virtual'
    reader = UnityReader()
    env = reader.environment(folder / bundle)
    objects = {o.path_id: o for o in env.objects}
    externals = reader.external_cabs(folder / bundle)
    scripts = {}
    def kind(obj):
        file_id, path_id = struct.unpack_from('<iq', obj.get_raw_data(), 16)
        if file_id not in scripts:
            path = folder / cabs[externals[file_id - 1]]
            scripts[file_id] = {o.path_id: o.read().m_ClassName for o in
                                reader.environment(path).objects if o.type.name == 'MonoScript'}
        return scripts[file_id][path_id]

    def lookup(ptr):
        if not ptr['m_PathID']:
            return {}
        if ptr['m_FileID']:
            raise ValueError('Unexpected external animation data')
        return objects[ptr['m_PathID']].read_typetree()

    def components(go):
        return {kind(obj): obj.read_typetree() for ref in go.m_Component
                if (obj := ref.component.deref()).type.name == 'MonoBehaviour'}

    def children(transform):
        yield objects[transform['m_GameObject']['m_PathID']].read()
        for child in transform['m_Children']:
            yield from children(lookup(child))

    for obj in objects.values():
        if obj.type.name != 'GameObject':
            continue
        go = obj.read()
        if not go.m_Name.startswith('CHA_'):
            continue
        transform = go.m_Component[0].component.deref().read_typetree()
        if transform['m_Father']['m_PathID']:
            continue
        controls = components(go)
        if 'CustomLive2dExpressionController' not in controls:
            continue
        meshes = {}
        textures = set()
        for child in children(transform):
            parts = components(child)
            if 'CustomLive2dDrawable' not in parts:
                continue
            draw = parts['CustomLive2dDrawable']
            render = parts['CustomLive2dRender']
            texture = render['_mainTexture']
            textures.add((texture['m_FileID'], texture['m_PathID']))
            size = len(draw['VertexPositions'])
            if (len(draw['VertexUvs']) != size or max(draw['Indices']) >= size
                    or min(draw['Indices']) < 0 or len(draw['Indices']) % 3
                    or child.m_Name in meshes):
                raise ValueError(f'Invalid mesh: {child.m_Name}')
            meshes[child.m_Name] = dict(
                index=len(meshes), count=size, base=pack(draw['VertexPositions']),
                uv=pack(draw['VertexUvs']), triangles=draw['Indices'],
                masks=draw['Masks'], opacity=render['_opacity'], order=render['_renderOrder'])
        for mesh in meshes.values():
            mesh['masks'] = [meshes[n]['index'] for n in mesh['masks']]
        if len(textures) != 1:
            raise ValueError(f'{go.m_Name}: expected a single texture')
        file_id, path_id = textures.pop()
        if not file_id:
            raise ValueError('Expected external prefab texture')
        tex_path = folder / cabs[externals[file_id - 1]]
        expressions = []
        refs = lookup(controls['CustomLive2dExpressionController']['ExpressionsList']).get('ListExpression', [])
        for i, ref in enumerate(refs):
            value = lookup(ref)
            expr = dict(name=value['ExpressionName'], duration=value['FadeInTime'],
                        pose=track(value, meshes, 'expression'))
            for key, ctrl, field in [('eyes', 'EyesBlink', 'EyesBlinkData'), ('mouth', 'Mouth', 'LipSynchData')]:
                clips = controls['CustomLive2d' + ctrl + 'Controller'][field]
                clip = lookup(clips[i]) if i < len(clips) else {}
                if clip and not clip['m_Name'].endswith(expr['name']):
                    clip = next((c for ptr in clips if (c := lookup(ptr)) and c['m_Name'].endswith(expr['name'])), {})
                expr[key] = track(clip, meshes, key) if clip else []
            expressions.append(expr)
        motions = []
        for ref in lookup(controls['CustomLive2dMotions']['motionDataList']).get('ListMotion', []):
            value = lookup(ref)
            motions.append(dict(name=value['MotionName'], pose=track(value, meshes, 'motion'),
                                visible=value['MotionAffectVisibleIndex']))
        data = dict(version=1, meshes=list(meshes.values()), expressions=expressions, motions=motions)
        yield go.m_Name, data, tex_path, path_id
