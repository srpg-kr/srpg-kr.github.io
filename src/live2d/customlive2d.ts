/** Read the baked Unity mesh tracks without instantiating a Cubism Core model. */
type Track = {
  mesh: number; blocks: string[]; frames: number[];
  opacity?: number[]; order?: number[]; decoded?: Float32Array[];
};
type Pose = {name: string; pose: Track[]; eyes: Track[]; mouth: Track[]; duration: number};
type LayerControl = {
  id: string; name: string; maximum: number; expression: string; meshes: number[];
};
type Motion = {name: string; pose: Track[]; visible: number[]};
type Part = {
  index: number; count: number; base: string; uv: string; triangles: number[];
  masks: number[]; opacity: number; order: number;
};
type Mesh = Part & {
  rest: Float32Array; points: Float32Array; alpha: number; layer: number;
  start: number; offset: number;
};

function unpack(encoded: string) {
  const raw = atob(encoded);
  const view = new DataView(Uint8Array.from(raw, c => c.charCodeAt(0)).buffer);
  const output = new Float32Array(raw.length / 2);
  for (let i = 0; i < output.length; ++i) output[i] = view.getInt16(2*i, true) / 10000;
  return output;
}

function shader(gl: WebGL2RenderingContext, type: number, text: string) {
  const s = gl.createShader(type)!;
  gl.shaderSource(s, text);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) || 'Shader error');
  return s;
}

class MeshRenderer {
  private program: WebGLProgram;
  private vao: WebGLVertexArrayObject;
  private buffers: WebGLBuffer[];
  private atlas: WebGLTexture;
  private mask: WebGLTexture;
  private target: WebGLFramebuffer;
  private transform: WebGLUniformLocation;
  private alpha: WebGLUniformLocation;
  private masked: WebGLUniformLocation;
  private size = '';
  private positions: Float32Array;
  private center: number[];
  private extent: number[];
  readonly meshes: Mesh[];

  constructor(private gl: WebGL2RenderingContext, parts: Part[], image: HTMLImageElement) {
    const program = this.program = gl.createProgram()!;
    const vertex = shader(gl, gl.VERTEX_SHADER, `#version 300 es
      layout(location=0) in vec2 position;
      layout(location=1) in vec2 uv;
      uniform vec4 transform;
      out vec2 coord;
      void main(){ gl_Position = vec4(position*transform.xy+transform.zw,0.,1.); coord=uv; }`);
    const fragment = shader(gl, gl.FRAGMENT_SHADER, `#version 300 es
      precision highp float;
      in vec2 coord;
      uniform sampler2D atlas;
      uniform sampler2D mask;
      uniform float alpha;
      uniform bool masked;
      out vec4 color;
      // Sample four subpixels in atlas space, including when drawing a mask.
      // The half-pixel gradients select the mip level for each subpixel.
      vec4 sampleAtlas(){
        vec2 dx = dFdx(coord) * 0.5;
        vec2 dy = dFdy(coord) * 0.5;
        vec2 a = (dx + dy) * 0.5;
        vec2 b = (dx - dy) * 0.5;
        return 0.25 * (
          textureGrad(atlas,coord+a,dx,dy) + textureGrad(atlas,coord-a,dx,dy) +
          textureGrad(atlas,coord+b,dx,dy) + textureGrad(atlas,coord-b,dx,dy));
      }
      void main(){
        float coverage = masked ? texelFetch(mask,ivec2(gl_FragCoord.xy),0).a : 1.;
        color = sampleAtlas() * (alpha*coverage);
      }`);
    gl.attachShader(program,vertex);
    gl.attachShader(program,fragment);
    gl.linkProgram(program);
    gl.deleteShader(vertex);
    gl.deleteShader(fragment);
    if (!gl.getProgramParameter(program,gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program)!);
    gl.useProgram(program);
    this.transform = gl.getUniformLocation(program,'transform')!;
    this.masked = gl.getUniformLocation(program,'masked')!;
    this.alpha = gl.getUniformLocation(program,'alpha')!;
    gl.uniform1i(gl.getUniformLocation(program,'mask'),1);
    this.vao = gl.createVertexArray()!;
    gl.bindVertexArray(this.vao);
    const count = parts.reduce((n,m) => n+m.count,0);
    this.positions = new Float32Array(2*count);
    const uvs = new Float32Array(2*count);
    const indices: number[] = [];
    let start = 0;
    let left = Infinity, right = -Infinity, bottom = Infinity, top = -Infinity;
    this.meshes = parts.map(part => {
      const rest = unpack(part.base);
      const mesh = {...part, rest, points: rest.slice(), start, offset: indices.length*4,
        layer: part.order, alpha: part.opacity};
      uvs.set(unpack(part.uv),start*2);
      for (const i of part.triangles) indices.push(i+start);
      for (let i=0; i<rest.length; i+=2) {
        left = Math.min(left,rest[i]); right = Math.max(right,rest[i]);
        bottom = Math.min(bottom,rest[i+1]); top = Math.max(top,rest[i+1]);
      }
      start += part.count;
      return mesh;
    });
    this.center = [(left+right)/2,(bottom+top)/2];
    this.extent = [right-left,top-bottom];
    this.buffers = [gl.createBuffer()!,gl.createBuffer()!,gl.createBuffer()!];
    for (let i=0; i<2; ++i) {
      gl.bindBuffer(gl.ARRAY_BUFFER,this.buffers[i]);
      gl.bufferData(gl.ARRAY_BUFFER,i ? uvs : this.positions,i ? gl.STATIC_DRAW : gl.DYNAMIC_DRAW);
      gl.enableVertexAttribArray(i);
      gl.vertexAttribPointer(i,2,gl.FLOAT,false,0,0);
    }
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,this.buffers[2]);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,new Uint32Array(indices),gl.STATIC_DRAW);
    gl.bindVertexArray(null);
    this.target = gl.createFramebuffer()!;
    this.mask = gl.createTexture()!;
    this.atlas = gl.createTexture()!;
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D,this.atlas);
    const flip = gl.getParameter(gl.UNPACK_FLIP_Y_WEBGL);
    const premultiply = gl.getParameter(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL,true);
    gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,image);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,flip);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL,premultiply);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
    gl.generateMipmap(gl.TEXTURE_2D);
  }

  draw(zoom: number, x: number, y: number) {
    const gl = this.gl;
    const w = gl.drawingBufferWidth, h = gl.drawingBufferHeight;
    if (!w || !h) return;
    gl.useProgram(this.program);
    gl.bindVertexArray(this.vao);
    gl.disable(gl.CULL_FACE);
    gl.disable(gl.DEPTH_TEST);
    gl.disable(gl.SCISSOR_TEST);
    gl.blendFunc(gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
    const scale = 1.9*zoom*Math.min(w/this.extent[0],h/this.extent[1]);
    gl.uniform4f(this.transform,scale/w,scale/h,(x*Math.min(w,h)-this.center[0]*scale)/w,
      (y*Math.min(w,h)-this.center[1]*scale)/h);
    for (const part of this.meshes) this.positions.set(part.points,part.start*2);
    gl.bindBuffer(gl.ARRAY_BUFFER,this.buffers[0]);
    gl.bufferSubData(gl.ARRAY_BUFFER,0,this.positions);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D,this.atlas);
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D,this.mask);
    const size = w+'x'+h;
    if (size !== this.size) {
      this.size = size;
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,w,h,0,gl.RGBA,gl.UNSIGNED_BYTE,null);
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
      gl.bindFramebuffer(gl.FRAMEBUFFER,this.target);
      gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,this.mask,0);
      gl.bindFramebuffer(gl.FRAMEBUFFER,null);
    }
    const paint = (m: Mesh, opacity: number, mask: boolean) => {
      gl.uniform1f(this.alpha,opacity);
      gl.uniform1i(this.masked,mask ? 1 : 0);
      gl.drawElements(gl.TRIANGLES,m.triangles.length,gl.UNSIGNED_INT,m.offset);
    };
    let lastMask = '';
    for (const m of this.meshes.slice().sort((a,b)=>a.layer-b.layer)) {
      if (m.alpha < 0.001) continue;
      const key = m.masks.join(',');
      if (key && key !== lastMask) {
        gl.bindTexture(gl.TEXTURE_2D,this.atlas);
        gl.bindFramebuffer(gl.FRAMEBUFFER,this.target);
        gl.clearBufferfv(gl.COLOR,0,[0,0,0,0]);
        for (const index of m.masks) paint(this.meshes[index],1,false);
        gl.bindFramebuffer(gl.FRAMEBUFFER,null);
        gl.bindTexture(gl.TEXTURE_2D,this.mask);
        lastMask = key;
      }
      paint(m,m.alpha,!!key);
    }
    gl.bindVertexArray(null);
    gl.bindTexture(gl.TEXTURE_2D,null);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D,null);
    gl.enable(gl.DEPTH_TEST);
    gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);
  }

  dispose() {
    const gl = this.gl;
    gl.deleteTexture(this.atlas);
    gl.deleteTexture(this.mask);
    gl.deleteFramebuffer(this.target);
    gl.deleteVertexArray(this.vao);
    this.buffers.forEach(buffer=>gl.deleteBuffer(buffer));
    gl.deleteProgram(this.program);
  }
}

// Interpolate the recorded vertex blocks. Motion offsets are relative to the
// neutral mesh; expression-specific eye and lip tracks contain absolute poses.
function applyTracks(meshes: Mesh[], tracks: Track[], fraction: number, motion?: Motion) {
  for (const t of tracks) {
    const m = meshes[t.mesh];
    const frame = (t.frames.length-1)*fraction;
    const i = Math.floor(frame), j = Math.ceil(frame), mix = frame-i;
    const decoded = t.decoded ??= t.blocks.map(unpack);
    const a = decoded[t.frames[i]] ?? m.rest, b = decoded[t.frames[j]] ?? m.rest;
    for (let k=0; k<m.points.length; ++k) {
      const value = a[k]+(b[k]-a[k])*mix;
      m.points[k] = motion ? m.points[k]+value-m.rest[k] : value;
    }
    if (t.opacity && (!motion || motion.visible.includes(m.index))) {
      m.alpha = t.opacity[i]+(t.opacity[j]-t.opacity[i])*mix;
    }
    if (!motion && t.order) m.layer = t.order[Math.round(frame)];
  }
}

export class CustomLive2D {
  readonly custom = true;
  private controller = new AbortController();
  private renderer?: MeshRenderer;
  private expressions: Pose[] = [];
  private motions: Motion[] = [];
  private controls: LayerControl[] = [];
  private overrides = new Map<string, number>();
  private current?: Pose;
  private previous?: Pose;
  private started = 0;
  private motion?: Motion;
  private motionStart = 0;
  private blink = true;
  private mouth = 0;
  error = '';
  get ready() { return !!this.renderer; }

  constructor(readonly id: string, gl: WebGL2RenderingContext, dir: string) {
    this.load(gl,dir).catch(error => {
      if (this.controller.signal.aborted) return;
      this.error = 'Failed to load '+this.id;
      console.error(this.error,error);
    });
  }

  private async load(gl: WebGL2RenderingContext, dir: string) {
    const signal = this.controller.signal;
    const response = await fetch(dir+this.id+'.custom.json',{signal});
    if (!response.ok) throw new Error(response.statusText);
    const data = await response.json();
    if (data.version !== 1 || !data.meshes.length) throw new Error('Invalid CustomLive2d data');
    const image = new Image();
    image.crossOrigin = 'anonymous';
    image.src = dir+'texture.png';
    await image.decode();
    if (signal.aborted) return;
    this.expressions = data.expressions;
    this.motions = data.motions;
    this.controls = data.parameters ?? [];
    this.current = this.neutral();
    this.renderer = new MeshRenderer(gl,data.meshes,image);
  }

  private neutral() {
    return this.expressions.find(x=>/_idle_/i.test(x.name)) ?? this.expressions[0];
  }
  getAvailableExpressions() { return this.expressions.map(e=>e.name); }
  getAvailableMotionGroups() { return this.motions.length ? ['Motion'] : []; }
  getAvailableMotions() { return this.motions.map(m=>m.name); }
  getParameters() { return []; } // Cubism handles are unavailable for baked meshes.
  getLayerControls() {
    return this.controls.map(control => {
      const baseline = control.expression === this.current?.name ? control.maximum : 0;
      return {...control, baseline, value: this.overrides.get(control.id) ?? baseline};
    });
  }
  setLayer(id: string, value: number) {
    const control = this.controls.find(p => p.id === id);
    if (!control || !Number.isFinite(value)) return;
    const baseline = control.expression === this.current?.name ? control.maximum : 0;
    if (value === baseline) this.overrides.delete(id);
    else this.overrides.set(id, Math.min(control.maximum, Math.max(0, value)));
  }
  private applyLayers(meshes: Mesh[]) {
    for (const [id, value] of this.overrides) {
      const control = this.controls.find(p => p.id === id)!;
      const pose = this.expressions.find(e => e.name === control.expression)!;
      for (const index of control.meshes) {
        const track = pose.pose.find(t => t.mesh === index)!;
        // Recorded fades are eased. Use opacity to locate the actual parameter value.
        const alpha = track.opacity!;
        const end = alpha.length - 1;
        const target = alpha[end] * value / control.maximum;
        const hi = alpha.findIndex(a => a >= target);
        const frame = hi <= 0 ? 0 : hi-1 + (target-alpha[hi-1])/(alpha[hi]-alpha[hi-1]);
        applyTracks(meshes, [track], end ? frame/end : 0);
        meshes[index].alpha = target;
      }
    }
  }
  get hasMouth() { return this.expressions.some(e=>e.mouth.length); }
  get hasEyes() { return this.expressions.some(e=>e.eyes.length); }
  setMouth(value: number) { this.mouth = value; }
  setEyeBlink(value: boolean) { this.blink = value; }
  setExpression(name: string) {
    this.overrides.clear();
    const next = this.expressions.find(e=>e.name===name) ?? this.neutral();
    if (next === this.current) return;
    this.previous = this.current;
    this.current = next;
    this.started = performance.now();
  }
  play(name: string) {
    this.motion = this.motions.find(m=>m.name===name);
    this.motionStart = performance.now();
  }
  stopAllMotions() { this.motion = undefined; }
  draw(zoom: number, x: number, y: number) {
    if (!this.renderer) return;
    const meshes = this.renderer.meshes;
    const now = performance.now();
    for (const m of meshes) {
      m.points.set(m.rest);
      m.alpha = m.opacity;
      m.layer = m.order;
    }
    const e = this.current;
    if (e) {
      const t = Math.min(1,(now-this.started)/Math.max(100,e.duration*1000));
      if (this.previous && t<0.5) applyTracks(meshes,this.previous.pose,1-t*2);
      else applyTracks(meshes,e.pose, this.previous ? 2*t-1 : 1);
      if (t===1) {
        this.previous = undefined;
        this.applyLayers(meshes);
        const phase = (now%3800)/225;
        if (this.blink && phase<1) applyTracks(meshes,e.eyes,Math.sin(phase*Math.PI));
        if (this.mouth) applyTracks(meshes,e.mouth,1-this.mouth);
      }
    }
    if (this.motion) {
      const seconds = Number(this.motion.name.match(/([0-9.]+)s$/)?.[1]) || 1;
      const fraction = (now-this.motionStart)/(1000*seconds);
      if (fraction >= 1) this.stopAllMotions();
      else applyTracks(meshes,this.motion.pose,fraction,this.motion);
    }
    this.renderer.draw(zoom,x,y);
  }
  release() {
    this.controller.abort();
    this.renderer?.dispose();
    this.renderer = undefined;
  }
}
