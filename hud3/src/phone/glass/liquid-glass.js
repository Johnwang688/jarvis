// Vendored from the owner's claude-liquid-glass skill (lib/liquid-glass.js, 2026-12-01).
// Local changes for the phone, each marked LOCAL; carry them over when re-vendoring:
//   - a frame is drawn only when a shape, the light, the scroll or the canvas changed (battery)
//   - option orbit: false keeps an idle light still instead of circling
//   - data-glass-glint="0..1" scales the glint on a shape's face (the rim keeps its own)
//   - destroy() releases the WebGL context, and a context lost after destroy() is ignored
//   - the frame loop stops once the scene has settled and wakes on pointer, layout, DOM,
//     transition, scroll, font and visibility events, and when a glass element changes size
//     (it still runs while the light orbits); changes inside a [hidden] subtree are ignored
//   - option fallback: false tears the engine down on WebGL context loss instead of
//     switching to the CSS fallback, so the page's own styles return
/* liquid-glass.js: real Liquid Glass (refraction, rim, reflection) for any page. No dependencies.
 *
 *   <link rel="stylesheet" href="liquid-glass.css">
 *   <script src="liquid-glass.js"></script>
 *   <div id="stage">  ...  <div class="lg-pill" data-glass>Hello</div>  ...  </div>
 *   <script> const lg = LiquidGlass.mount(document.getElementById('stage')); </script>
 *
 * How it works: WebGL can't read the DOM, so the stage gets a canvas BEHIND its children. The
 * canvas paints a background (a built-in scene, an image, a video, or your own canvas) and, for
 * every [data-glass] element inside the stage, draws real glass under that element's box using
 * a rounded-rect signed distance field:
 *   refraction  read the background pushed inward along the edge normal, hardest at the rim,
 *               plus a slight zoom to the centre and an R/G/B split (chromatic fringe)
 *   rim         a thin bright band within rimW px of the edge, brighter on the side facing the light
 *   reflection  Blinn-Phong glint from a point light over the stage; the glass moves, the light
 *               doesn't, so the glint slides
 * The element itself stays transparent and only carries text and controls. Without WebGL it
 * falls back to CSS (a small blur, a CSS rim and a script-moved glint; no refraction).
 *
 * Element attributes:
 *   data-glass            "clear" (default; no blur, light tint) or "regular" (frosted, darker:
 *                         use for cards and text-heavy surfaces so text stays readable)
 *   data-glass-tint="2"   tint multiplier for this element (more = darker = more readable text)
 *   data-glass-frost="3"  blur radius in px for this element
 *   data-drag             the element can be dragged around the stage (mouse and touch)
 *   data-nodrag           on a child: pressing here doesn't start a drag
 * The shape's corner radius comes from the element's CSS border-radius (50% works).
 * Topmost wins: later elements in DOM order sit on top. At most 16 glass shapes are visible at once.
 */
(function (global) {
  'use strict';

  var MAX = 16;

  var VS = 'attribute vec2 aPos;\nvoid main(){ gl_Position = vec4(aPos, 0.0, 1.0); }';

  var FS = [
    'precision highp float;',
    '#define MAX ' + MAX,
    'uniform sampler2D uBg;',
    'uniform vec2  uRes;       // drawing buffer, device px',
    'uniform float uDpr;',
    'uniform vec2  uTile;      // background size, CSS px',
    'uniform float uScroll;    // background scroll, CSS px',
    'uniform float uWrap;      // 1 = background tiles vertically, 0 = clamp',
    'uniform int   uCount;',
    'uniform vec4  uRect[MAX]; // centre x, centre y, half w, half h (CSS px, y down)',
    'uniform vec4  uMeta[MAX]; // corner radius, frost px, tint multiplier, lift 0..1',
    'uniform float uGlint[MAX]; // LOCAL: glint on the face, 0..1',
    'uniform vec3  uLight;     // point light x, y over the stage, and height (CSS px)',
    'uniform float uBend, uRimW, uSpecPow, uTint, uChroma, uMag;',
    'uniform vec3  uOn;        // refraction, rim, reflection switches (0 or 1)',
    'uniform float uGlass;     // 0 = background only ("filter" mode)',
    '',
    'vec3 scene(vec2 p){',
    '  p.x = clamp(p.x, 0.5, uTile.x - 0.5);',
    '  float y = (p.y + uScroll) / uTile.y;',
    '  y = uWrap > 0.5 ? fract(y) : clamp(y, 0.5 / uTile.y, 1.0 - 0.5 / uTile.y);',
    '  return texture2D(uBg, vec2(p.x / uTile.x, y)).rgb;',
    '}',
    'float sdRR(vec2 q, vec2 b, float r){',
    '  vec2 d = abs(q) - b + r;',
    '  return length(max(d, 0.0)) + min(max(d.x, d.y), 0.0) - r;',
    '}',
    'vec3 chroma(vec2 sp, vec2 off){',
    '  return vec3(scene(sp + off * (1.0 + uChroma)).r, scene(sp + off).g, scene(sp + off * (1.0 - uChroma)).b);',
    '}',
    'void main(){',
    '  vec2 p = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;',
    '  vec3 col = scene(p);',
    '  if (uGlass < 0.5) { gl_FragColor = vec4(col, 1.0); return; }',
    '  float shade = 0.0; vec4 R = vec4(0.0), M = vec4(0.0); float dTop = 1e5; float G = 1.0;',
    '  for (int i = 0; i < MAX; i++) {',
    '    if (i >= uCount) break;',
    '    vec4 r = uRect[i]; vec4 m = uMeta[i];',
    '    float rad = min(m.x, min(r.z, r.w));',
    '    vec2 q = p - r.xy;',
    '    float ds = sdRR(q - vec2(0.0, 5.0 + 8.0 * m.w), r.zw, rad);',
    '    shade = max(shade, (1.0 - smoothstep(-6.0, 20.0 + 14.0 * m.w, ds)) * (0.20 + 0.14 * m.w));',
    '    float d = sdRR(q, r.zw, rad);',
    '    if (d < 1.0) { R = r; M = m; dTop = d; G = uGlint[i]; }',
    '  }',
    '  col *= 1.0 - shade;',
    '  if (dTop > 1.0) { gl_FragColor = vec4(col, 1.0); return; }',
    '  vec2 c = R.xy, b = R.zw;',
    '  float rad = min(M.x, min(b.x, b.y));',
    '  vec2 q = p - c;',
    '  float inside = -dTop;',
    '  float e = 0.75;',
    '  vec2 n = vec2(sdRR(q + vec2(e, 0.0), b, rad) - sdRR(q - vec2(e, 0.0), b, rad),',
    '                sdRR(q + vec2(0.0, e), b, rad) - sdRR(q - vec2(0.0, e), b, rad));',
    '  n = normalize(n + 1e-6);',
    '  float minHalf = min(b.x, b.y);',
    '  float bezel = min(minHalf * 0.8, 36.0);',
    '  float edge = 1.0 - clamp(inside / bezel, 0.0, 1.0);',
    '  float h = sqrt(max(1.0 - edge * edge, 0.0));',
    '  // refraction',
    '  vec2 off = -n * uBend * bezel * uOn.x * pow(edge, 1.35);',
    '  float mag = uMag * uOn.x * (0.6 + 0.4 * clamp(48.0 / minHalf, 0.0, 1.0));',
    '  vec2 sp = c + q * (1.0 - mag);',
    '  vec3 g = chroma(sp, off);',
    '  if (M.y > 0.0) { float f = M.y;',
    '    g = (g * 2.0 + chroma(sp + vec2(f, 0.0), off) + chroma(sp - vec2(f, 0.0), off)',
    '       + chroma(sp + vec2(0.0, f), off) + chroma(sp - vec2(0.0, f), off)) / 6.0; }',
    '  float lum = dot(g, vec3(0.299, 0.587, 0.114));',
    '  g = mix(vec3(lum), g, 1.18);',
    '  g = mix(g, vec3(0.055, 0.06, 0.075), clamp(uTint * M.z, 0.0, 0.92));',
    '  // rim',
    '  vec2 toL = normalize(uLight.xy - c + vec2(1e-4));',
    '  float facing = dot(n, toL);',
    '  float rim = smoothstep(uRimW, 0.0, inside);',
    '  g += uOn.y * 0.9 * rim * (0.30 + 0.70 * pow(max(facing, 0.0), 1.2) + 0.35 * pow(max(-facing, 0.0), 2.0));',
    '  // reflection',
    '  float s = edge / max(h, 0.12);',
    '  vec2 dome = q / max(max(b.x, b.y), 1.0) * 1.2;',
    '  vec3 N = normalize(vec3(n * s * 0.85 + dome, 1.0));',
    '  vec3 L = normalize(uLight - vec3(p, h * bezel * 0.6));',
    '  vec3 H = normalize(L + vec3(0.0, 0.0, 1.0));',
    '  float spec = pow(max(dot(N, H), 0.0), uSpecPow * mix(2.5, 1.0, edge));',
    '  g += uOn.z * spec * (0.55 * G + 0.6 * edge);',
    '  float a = smoothstep(0.75, -0.75, dTop);',
    '  gl_FragColor = vec4(mix(col, clamp(g, 0.0, 1.0), a), 1.0);',
    '}'
  ].join('\n');

  // ---------------------------------------------------------------- WebGL renderer
  function createRenderer(canvas) {
    var gl = null;
    try {
      gl = canvas.getContext('webgl', { antialias: false, alpha: false, premultipliedAlpha: false }) ||
           canvas.getContext('experimental-webgl');
    } catch (e) { gl = null; }
    if (!gl) return null;
    function compile(type, src) {
      var s = gl.createShader(type);
      gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error('liquid-glass shader: ' + gl.getShaderInfoLog(s));
      return s;
    }
    var prog = gl.createProgram();
    try {
      gl.attachShader(prog, compile(gl.VERTEX_SHADER, VS));
      gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, FS));
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(prog));
    } catch (e) { console.warn(e); return null; }
    gl.useProgram(prog);
    var buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
    var aPos = gl.getAttribLocation(prog, 'aPos');
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);
    var tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    var U = {};
    ['uBg', 'uRes', 'uDpr', 'uTile', 'uScroll', 'uWrap', 'uCount', 'uRect', 'uMeta', 'uLight', 'uBend', 'uRimW',
     'uSpecPow', 'uTint', 'uChroma', 'uMag', 'uOn', 'uGlass', 'uGlint'].forEach(function (k) { U[k] = gl.getUniformLocation(prog, k); });
    gl.uniform1i(U.uBg, 0);
    var rects = new Float32Array(MAX * 4), metas = new Float32Array(MAX * 4), glints = new Float32Array(MAX);
    var tile = [1, 1], wrap = 0;
    return {
      gl: gl,
      /** Uploads the background. Throws SecurityError for a cross-origin (tainted) image. */
      setScene: function (src, w, h, tiles) {
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, src);
        tile = [w, h]; wrap = tiles ? 1 : 0;
      },
      render: function (st) {
        var n = Math.min(st.shapes.length, MAX);
        for (var i = 0; i < n; i++) {
          var s = st.shapes[i];
          rects.set([s.cx, s.cy, s.hw, s.hh], i * 4);
          metas.set([s.r, s.frost, s.tint, s.lift], i * 4);
          glints[i] = s.glint;  // LOCAL
        }
        gl.viewport(0, 0, canvas.width, canvas.height);
        gl.uniform2f(U.uRes, canvas.width, canvas.height);
        gl.uniform1f(U.uDpr, st.dpr);
        gl.uniform2f(U.uTile, tile[0], tile[1]);
        gl.uniform1f(U.uScroll, st.scroll);
        gl.uniform1f(U.uWrap, wrap);
        gl.uniform1i(U.uCount, n);
        gl.uniform4fv(U.uRect, rects);
        gl.uniform4fv(U.uMeta, metas);
        gl.uniform1fv(U.uGlint, glints);  // LOCAL
        gl.uniform3f(U.uLight, st.light[0], st.light[1], st.light[2]);
        gl.uniform1f(U.uBend, st.p.bend);
        gl.uniform1f(U.uRimW, st.p.rimW);
        gl.uniform1f(U.uSpecPow, st.p.specPow);
        gl.uniform1f(U.uTint, st.p.tint);
        gl.uniform1f(U.uChroma, st.p.chroma);
        gl.uniform1f(U.uMag, st.p.mag);
        gl.uniform3f(U.uOn, st.p.refraction ? 1 : 0, st.p.rim ? 1 : 0, st.p.reflection ? 1 : 0);
        gl.uniform1f(U.uGlass, st.glass ? 1 : 0);
        gl.drawArrays(gl.TRIANGLES, 0, 3);
      }
    };
  }

  // ---------------------------------------------------------------- Built-in scene
  // A colourful, vertically seamless tile: bold type, a grid, rings, stripes. Hard edges and
  // straight lines make the refraction obvious. Drawn in code: no images, works from file://.
  function rng(seed) {
    return function () {
      seed = (seed + 0x6d2b79f5) | 0;
      var t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  function demoTileHeight(h) { return Math.ceil(Math.max(1536, h * 1.8) / 128) * 128; }
  function paintDemo(w, T, dpr, opts) {
    opts = opts || {};
    var font = opts.font || '"Plus Jakarta Sans", system-ui, "Segoe UI", sans-serif';
    var words = opts.words || ['LIQUID', 'GLASS', 'BENDS', 'LIGHT', 'RIM', 'GLINT', 'LENS'];
    var stops = opts.colors || ['#1c2a78', '#5a2a9c', '#c23579', '#f0653e', '#f5b53a', '#2bb39a', '#1e7fd0', '#1c2a78'];
    var c = document.createElement('canvas');
    c.width = Math.max(1, Math.round(w * dpr)); c.height = Math.max(1, Math.round(T * dpr));
    var g = c.getContext('2d');
    g.scale(c.width / w, c.height / T);
    var R = rng(11);
    function wrapped(fn) { for (var k = -1; k <= 1; k++) { g.save(); g.translate(0, k * T); fn(); g.restore(); } }
    var grad = g.createLinearGradient(0, 0, 0, T);
    stops.forEach(function (s, i) { grad.addColorStop(i / (stops.length - 1), s); });
    g.fillStyle = grad; g.fillRect(0, 0, w, T);
    var side = g.createLinearGradient(0, 0, w, 0);
    side.addColorStop(0, 'rgba(0,0,0,0.28)'); side.addColorStop(0.55, 'rgba(0,0,0,0)'); side.addColorStop(1, 'rgba(255,255,255,0.10)');
    g.fillStyle = side; g.fillRect(0, 0, w, T);
    for (var x = 0; x <= w; x += 32) { g.fillStyle = x % 128 === 0 ? 'rgba(255,255,255,0.5)' : 'rgba(255,255,255,0.26)'; g.fillRect(Math.round(x), 0, x % 128 === 0 ? 2 : 1, T); }
    for (var y = 0; y < T; y += 32) { g.fillStyle = y % 128 === 0 ? 'rgba(255,255,255,0.5)' : 'rgba(255,255,255,0.26)'; g.fillRect(0, y, w, y % 128 === 0 ? 2 : 1); }
    var hues = ['#ffd23f', '#ff5d8f', '#3ee0cf', '#7b5cff', '#ffffff', '#15171d', '#ff8a3d'];
    var nDiscs = Math.round(T / 150);
    for (var i = 0; i < nDiscs; i++) {
      (function (i) {
        var cx = R() * w, cy = (i + R() * 0.8) * (T / nDiscs), r = 34 + R() * Math.min(110, w * 0.2);
        var col = hues[Math.floor(R() * hues.length)], col2 = hues[Math.floor(R() * hues.length)], kind = i % 3;
        wrapped(function () {
          g.save(); g.beginPath(); g.arc(cx, cy, r, 0, Math.PI * 2); g.clip();
          if (kind === 0) {
            for (var rr = r, j = 0; rr > 2; rr -= r / 6, j++) { g.beginPath(); g.arc(cx, cy, rr, 0, Math.PI * 2); g.fillStyle = j % 2 ? '#15171d' : col; g.fill(); }
          } else {
            g.fillStyle = col; g.fillRect(cx - r, cy - r, r * 2, r * 2);
            if (kind === 1) { g.fillStyle = col2 === col ? '#15171d' : col2; for (var sx = -r; sx < r; sx += 14) g.fillRect(cx + sx, cy - r, 7, r * 2); }
          }
          g.restore();
        });
      })(i);
    }
    function stripes(y0, h) {
      g.save(); g.beginPath(); g.rect(0, y0, w, h); g.clip();
      g.fillStyle = 'rgba(10,10,14,0.55)'; g.fillRect(0, y0, w, h);
      g.fillStyle = 'rgba(255,255,255,0.85)';
      for (var s = -h; s < w + h; s += 28) { g.beginPath(); g.moveTo(s, y0 + h); g.lineTo(s + 14, y0 + h); g.lineTo(s + 14 + h, y0); g.lineTo(s + h, y0); g.closePath(); g.fill(); }
      g.restore();
    }
    function checker(y0, h, sq) {
      for (var cy = 0; cy < h; cy += sq) for (var cx = 0; cx < w; cx += sq) {
        g.fillStyle = ((cx / sq + cy / sq) & 1) ? 'rgba(255,255,255,0.9)' : 'rgba(14,15,18,0.85)'; g.fillRect(cx, y0 + cy, sq, sq);
      }
    }
    wrapped(function () { stripes(T * 0.40, 96); });
    wrapped(function () { checker(T * 0.80 - (T * 0.80) % 16, 64, 16); });
    wrapped(function () { stripes(T * 0.97, 72); });
    var fs = Math.max(84, Math.min(200, w * 0.27));
    g.textBaseline = 'middle';
    words.forEach(function (word, i) {
      var yy = (i + 0.5) * (T / words.length);
      wrapped(function () {
        g.font = '800 ' + fs + 'px ' + font;
        g.fillStyle = i % 2 ? 'rgba(18,19,24,0.88)' : 'rgba(255,255,255,0.95)';
        g.textAlign = i % 2 ? 'right' : 'left';
        g.fillText(word, i % 2 ? w - 10 : 10, yy);
      });
    });
    g.font = '600 12px ui-monospace, "Cascadia Code", Consolas, monospace';
    g.textAlign = 'left';
    var line = 'refraction · rim · reflection · ';
    while (g.measureText(line).width < w + 40) line += 'refraction · rim · reflection · ';
    for (var k = 0; k < 6; k++) {
      (function (k) {
        var yy = (k + 0.28) * (T / 6);
        wrapped(function () { g.fillStyle = 'rgba(255,255,255,0.8)'; for (var j = 0; j < 4; j++) g.fillText(line, 8 - j * 9, yy + j * 16); });
      })(k);
    }
    return c;
  }

  // Draws an image / video / canvas into a w x h canvas, "cover" fit.
  function cover(src, w, h, dpr) {
    var c = document.createElement('canvas');
    c.width = Math.max(1, Math.round(w * dpr)); c.height = Math.max(1, Math.round(h * dpr));
    var g = c.getContext('2d');
    var sw = src.naturalWidth || src.videoWidth || src.width || 0;
    var sh = src.naturalHeight || src.videoHeight || src.height || 0;
    if (!sw || !sh) { g.fillStyle = '#1b1d22'; g.fillRect(0, 0, c.width, c.height); return c; }
    var k = Math.max(c.width / sw, c.height / sh);
    g.drawImage(src, (c.width - sw * k) / 2, (c.height - sh * k) / 2, sw * k, sh * k);
    return c;
  }

  // ---------------------------------------------------------------- mount()
  var DEFAULTS = {
    background: 'demo',  // 'demo' | image URL | <img> | <video> | <canvas> | function (w, h, dpr) -> canvas or {canvas, height, tile}
    demo: null,          // options for the demo scene: {words, colors, font}
    bend: 0.55,          // refraction strength at the rim, in bezel widths
    mag: 0.14,           // zoom toward the centre
    chroma: 0.1,         // R/G/B split
    rimW: 2.4,           // rim band width, px
    specPow: 120,        // glint sharpness
    tint: 0.24,          // dark tint amount
    refraction: true, rim: true, reflection: true,
    drift: null,         // background scroll speed px/s (null = 22 for 'demo', 0 otherwise; true = 22)
    light: 'pointer',    // 'pointer' (follows the pointer, orbits when idle) | 'orbit' | 'static'
    drag: true,          // enable [data-drag]
    fixed: false,        // canvas covers the viewport (use when the stage is a whole scrolling page)
    maxDpr: 2,
    forceCss: false      // skip WebGL (also: add ?nogl to the URL)
  };

  function mount(stage, options) {
    var p = Object.assign({}, DEFAULTS, options || {});
    var reduceMotion = global.matchMedia ? global.matchMedia('(prefers-reduced-motion: reduce)') : { matches: false };
    var forceCss = p.forceCss || /[?&]nogl\b/.test(location.search);
    var mode = 'glass';
    var destroyed = false;

    if (getComputedStyle(stage).position === 'static') stage.style.position = 'relative';
    stage.style.isolation = 'isolate';
    stage.classList.add('lg-stage');

    var canvas = document.createElement('canvas');
    canvas.className = 'lg-canvas';
    canvas.setAttribute('aria-hidden', 'true');
    // !important inline so page rules like `#stage > * { max-width: 440px }` can't resize it.
    function canvasCss() {
      return ['position:' + (p.fixed ? 'fixed' : 'absolute'), 'inset:0', 'width:100%', 'height:100%',
        'max-width:none', 'max-height:none', 'min-width:0', 'min-height:0', 'margin:0', 'padding:0', 'border:0',
        'transform:none', 'display:block', 'z-index:-1', 'pointer-events:none']
        .map(function (d) { return d + ' !important'; }).join(';');
    }
    canvas.style.cssText = canvasCss();
    stage.insertBefore(canvas, stage.firstChild);

    var R = forceCss ? null : createRenderer(canvas);
    var ctx2d = null;
    function goCss(reason) {
      if (reason) console.warn('liquid-glass: ' + reason + '; using the CSS fallback.');
      R = null;
      var c2 = canvas.cloneNode(false);  // a canvas with a webgl context can't give a 2D one
      canvas.replaceWith(c2); canvas = c2;
      ctx2d = canvas.getContext('2d');
      stage.classList.add('lg-css');
      resize(true);
    }
    // LOCAL: the context-loss handler is registered once api exists (see the end of mount).
    var lostCanvas = null;
    function onContextLost(e) {
      e.preventDefault();
      if (destroyed) return;
      if (p.fallback === false) api.destroy(); else goCss('WebGL context lost');
    }

    // ---- background
    var bgSpec = null, bgCanvas = null, bgH = 1, bgTiles = false, scroll = 0;
    var dirty = true;  // LOCAL: the next frame must draw
    var dpr = 1, W = 1, H = 1;
    function resolveBackground(b) {
      if (b == null || b === 'demo') {
        return { speed: 22, paint: function (w, h, d) { var T = demoTileHeight(h); return { canvas: paintDemo(w, T, d, p.demo), height: T, tile: true }; } };
      }
      if (typeof b === 'function') {
        return { speed: 0, paint: function (w, h, d) { var r = b(w, h, d); return r instanceof HTMLCanvasElement ? { canvas: r, height: h, tile: false } : r; } };
      }
      if (typeof b === 'string') {
        var img = new Image();
        img.crossOrigin = 'anonymous';
        img.onload = function () { if (!destroyed) paintBackground(); };
        img.onerror = function () { console.warn('liquid-glass: could not load background ' + b); };
        img.src = b;
        b = img;
      }
      var live = typeof HTMLVideoElement !== 'undefined' && b instanceof HTMLVideoElement;
      if (!live && b instanceof HTMLImageElement && !b.complete) b.addEventListener('load', function () { if (!destroyed) paintBackground(); });
      return { speed: 0, live: live, paint: function (w, h, d) { return { canvas: cover(b, w, h, live ? 1 : d), height: h, tile: false }; } };
    }
    function paintBackground() {
      var r = bgSpec.paint(W, H, dpr);
      bgCanvas = r.canvas; bgH = r.height || H; bgTiles = !!r.tile;
      dirty = true;  // LOCAL
      wake();
      if (R) {
        try { R.setScene(bgCanvas, W, bgH, bgTiles); }
        catch (e) { goCss('background image is cross-origin or loaded from file:// (' + e.name + '); serve it from the same origin over http'); }
      }
    }
    function driftSpeed() {
      if (reduceMotion.matches || !bgTiles) return 0;
      if (p.drift === true) return 22;
      if (p.drift === false) return 0;
      return p.drift == null ? bgSpec.speed : p.drift;
    }

    // ---- size
    function stageRect() {
      if (p.fixed) return { left: 0, top: 0, right: innerWidth, bottom: innerHeight, width: innerWidth, height: innerHeight };
      return stage.getBoundingClientRect();
    }
    function resize(force) {
      if (destroyed) return;
      var r = stageRect();
      var nd = Math.min(global.devicePixelRatio || 1, p.maxDpr);
      var nw = Math.max(1, Math.round(r.width)), nh = Math.max(1, Math.round(r.height));
      var changed = force === true || nw !== W || Math.abs(nh - H) > (bgTiles ? 40 : 0) || nd !== dpr;
      W = nw; H = nh; dpr = nd;
      canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
      dirty = true;  // LOCAL: resizing clears the canvas
      wake();
      if (changed || !bgCanvas) paintBackground();
    }

    // ---- glass elements (re-scanned automatically when the DOM changes)
    var els = [], lift = new WeakMap();
    var sizeRo = 'ResizeObserver' in global ? new ResizeObserver(function () { wake(); }) : null;  // LOCAL
    function scan() {
      var next = Array.prototype.slice.call(stage.querySelectorAll('[data-glass]'));
      // LOCAL: re-observe sizes only when the set changes; a fresh observe reports once and wakes.
      var same = next.length === els.length && next.every(function (el, i) { return el === els[i]; });
      els = next;
      if (sizeRo && !same) { sizeRo.disconnect(); els.forEach(function (el) { sizeRo.observe(el); }); }
    }
    // LOCAL: wake on any change, except one inside a [hidden] subtree (a ticking countdown in a
    // hidden tab moves no glass); showing or hiding a panel still wakes.
    var mo = new MutationObserver(function (records) {
      scan();
      for (var mi = 0; mi < records.length; mi++) {
        var rec = records[mi], node = rec.target.nodeType === 1 ? rec.target : rec.target.parentElement;
        if (rec.attributeName === 'hidden' || !node || !node.closest('[hidden]')) { wake(); return; }
      }
    });
    mo.observe(stage, { childList: true, subtree: true, attributes: true, characterData: true });
    scan();

    function radiusOf(el, w, h) {
      var raw = getComputedStyle(el).borderTopLeftRadius || '0';
      var v = parseFloat(raw) || 0;
      if (raw.indexOf('%') >= 0) v = v / 100 * Math.min(w, h);
      return Math.min(v, Math.min(w, h) / 2);
    }
    function glintOf(el) {  // LOCAL
      var g = el.dataset.glassGlint == null ? 1 : parseFloat(el.dataset.glassGlint);
      return isNaN(g) ? 1 : Math.max(0, Math.min(1, g));
    }
    function readShapes(sr, dt) {
      var out = [];
      for (var i = 0; i < els.length; i++) {
        var el = els[i], r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        if (r.right < sr.left - 40 || r.left > sr.right + 40 || r.bottom < sr.top - 40 || r.top > sr.bottom + 40) continue;
        var scale = el.offsetWidth ? r.width / el.offsetWidth : 1;
        var target = el.classList.contains('lg-lifted') || el.closest('.lg-dragging') ? 1 : 0;
        var l = lift.get(el) || 0;
        l += (target - l) * Math.min(1, dt * 10);
        lift.set(el, l);
        var regular = el.dataset.glass === 'regular';
        var frost = el.dataset.glassFrost != null ? parseFloat(el.dataset.glassFrost) : (regular ? 2.4 : 0);
        var tint = el.dataset.glassTint != null ? parseFloat(el.dataset.glassTint) : (regular ? 2.0 : 1);
        out.push({
          cx: r.left - sr.left + r.width / 2, cy: r.top - sr.top + r.height / 2,
          hw: r.width / 2, hh: r.height / 2,
          r: radiusOf(el, el.offsetWidth || r.width, el.offsetHeight || r.height) * scale,
          frost: frost || 0, tint: isNaN(tint) ? 1 : tint, lift: l, el: el,
          glint: glintOf(el)  // LOCAL
        });
      }
      return out.length > MAX ? out.slice(out.length - MAX) : out;  // keep the topmost
    }

    // ---- light
    var light = { x: 0, y: 0, z: 420 }, pointer = { x: 0, y: 0, active: false, last: -1e9 };
    var pointerTarget = p.fixed ? global : stage;
    var idleTimer = 0;  // LOCAL
    function onPointerMove(e) {
      wake();  // LOCAL
      clearTimeout(idleTimer);
      idleTimer = setTimeout(wake, 2600);  // the light leaves the pointer after 2.5 s idle
      var sr = stageRect();
      pointer.x = e.clientX - sr.left; pointer.y = e.clientY - sr.top;
      pointer.active = true; pointer.last = performance.now();
    }
    function onPointerLeave() { pointer.active = false; }
    pointerTarget.addEventListener('pointermove', onPointerMove);
    stage.addEventListener('pointerleave', onPointerLeave);
    function updateLight(t, dt) {
      var bx = W * 0.3, by = Math.min(H * 0.18, 180), tx = bx, ty = by;
      var idle = !pointer.active && t - pointer.last > 2500;
      if (p.light === 'pointer' && (pointer.active || !idle)) {
        tx = bx + (pointer.x - W / 2) * 0.9; ty = by + (pointer.y - H / 2) * 0.55;
      } else if (p.light !== 'static' && p.orbit !== false && !reduceMotion.matches) {  // LOCAL: orbit option
        tx = bx + Math.cos(t / 2600) * W * 0.28; ty = by + Math.sin(t / 3400) * H * 0.22;
      }
      if (!light.x && !light.y) { light.x = tx; light.y = ty; }
      var k = Math.min(1, dt * 6);
      light.x += (tx - light.x) * k; light.y += (ty - light.y) * k;
    }

    // ---- dragging
    var dragging = null, suppressClickUntil = 0;
    function onClickCapture(e) { if (performance.now() < suppressClickUntil) { e.stopPropagation(); e.preventDefault(); } }
    document.addEventListener('click', onClickCapture, true);
    function onDragStart(e) {
      if (!p.drag || e.button !== 0 || dragging) return;
      var el = e.target.closest('[data-drag]');
      if (!el || !stage.contains(el)) return;
      if (e.target.closest('input, textarea, select, [contenteditable], [data-nodrag], .lg-seg, .lg-slider')) return;
      var ox = parseFloat(el.dataset.lgDx) || 0, oy = parseFloat(el.dataset.lgDy) || 0;
      var r = el.getBoundingClientRect(), sr = stageRect();
      var d = { el: el, id: e.pointerId, x0: e.clientX, y0: e.clientY, moved: false,
        minX: ox + sr.left + 4 - r.left, maxX: ox + sr.right - 4 - r.right,
        minY: oy + sr.top + 4 - r.top, maxY: oy + sr.bottom - 4 - r.bottom };
      function move(ev) {
        if (ev.pointerId !== d.id) return;
        var dx = ev.clientX - d.x0, dy = ev.clientY - d.y0;
        if (!d.moved && Math.hypot(dx, dy) < 5) return;
        if (!d.moved) { d.moved = true; dragging = d; el.classList.add('lg-lifted'); }
        ev.preventDefault();
        var x = Math.max(d.minX, Math.min(d.maxX, ox + dx)), y = Math.max(d.minY, Math.min(d.maxY, oy + dy));
        el.dataset.lgDx = x; el.dataset.lgDy = y;
        el.style.translate = x + 'px ' + y + 'px';
      }
      function up(ev) {
        if (ev.pointerId !== d.id) return;
        global.removeEventListener('pointermove', move);
        global.removeEventListener('pointerup', up);
        global.removeEventListener('pointercancel', up);
        if (d.moved) suppressClickUntil = performance.now() + 60;
        el.classList.remove('lg-lifted');
        dragging = null;
      }
      global.addEventListener('pointermove', move, { passive: false });
      global.addEventListener('pointerup', up);
      global.addEventListener('pointercancel', up);
    }
    stage.addEventListener('pointerdown', onDragStart);

    // ---- frame loop
    var visible = true, lastT = performance.now(), raf = 0, frames = 0, fpsT = lastT, fps = 0;
    var lastSig = '';  // LOCAL: what the last drawn frame showed
    var io = null;
    if (!p.fixed && 'IntersectionObserver' in global) {
      io = new IntersectionObserver(function (es) { visible = es[0].isIntersecting; wake(); });
      io.observe(stage);
    }
    // LOCAL: frames run only while something can change; wake() restarts them.
    var settle = 0;
    function wake() {
      settle = 0;
      if (raf || destroyed) return;
      lastT = performance.now();
      raf = requestAnimationFrame(frame);
    }
    function moving() {
      return !!(bgSpec && bgSpec.live) || driftSpeed() > 0 || dragging
        || (p.light !== 'static' && p.orbit !== false && !reduceMotion.matches);
    }
    function frame(t) {
      raf = 0;
      var dt = Math.min(0.1, (t - lastT) / 1000);
      lastT = t;
      if (!visible || document.hidden) return;  // visibility and intersection wake it again
      if (!dragging && bgTiles) scroll = (scroll + dt * driftSpeed()) % bgH;
      if (bgSpec.live) paintBackground();
      var sr = stageRect();
      var shapes = readShapes(sr, dt);
      updateLight(t, dt);
      if (R) {
        // LOCAL: skip the draw when nothing it depends on changed; the canvas keeps the last frame.
        var sig = mode + '|' + scroll.toFixed(2) + '|' + light.x.toFixed(1) + ',' + light.y.toFixed(1);
        for (var si = 0; si < shapes.length; si++) {
          var sh = shapes[si];
          sig += '|' + [sh.cx, sh.cy, sh.hw, sh.hh, sh.r, sh.frost, sh.tint, sh.lift, sh.glint].map(function (v) { return v.toFixed(2); }).join(',');
        }
        if (dirty || sig !== lastSig) {
          dirty = false; lastSig = sig; settle = 0;
          R.render({ dpr: dpr, scroll: scroll, shapes: shapes, light: [light.x, light.y, light.z], p: p, glass: mode === 'glass' });
        } else {
          settle++;
        }
      } else if (ctx2d && bgCanvas) {
        var y = -scroll * dpr;
        ctx2d.setTransform(1, 0, 0, 1, 0, 0);
        ctx2d.drawImage(bgCanvas, 0, y);
        if (bgTiles) ctx2d.drawImage(bgCanvas, 0, y + bgCanvas.height);
        if (mode === 'glass') shapes.forEach(function (s) {
          var gx = 50 + Math.max(-1, Math.min(1, (light.x - s.cx) / (s.hw * 3))) * 38;
          var gy = 50 + Math.max(-1, Math.min(1, (light.y - s.cy) / (s.hh * 3))) * 38;
          s.el.style.setProperty('--lg-gx', gx.toFixed(1) + '%');
          s.el.style.setProperty('--lg-gy', gy.toFixed(1) + '%');
          s.el.style.setProperty('--lg-ga', p.reflection ? '.35' : '0');
        });
      }
      frames++;
      if (t - fpsT > 1000) { fps = Math.round(frames * 1000 / (t - fpsT)); frames = 0; fpsT = t; }
      if (!R || moving() || settle < 10) raf = requestAnimationFrame(frame);  // LOCAL: idle stops here
    }
    // LOCAL: events that can move a glass shape without a DOM mutation.
    function onVisibility() { if (!document.hidden) { dirty = true; wake(); } }
    stage.addEventListener('transitionrun', wake, true);
    stage.addEventListener('animationstart', wake, true);
    stage.addEventListener('scroll', wake, { capture: true, passive: true });
    document.addEventListener('visibilitychange', onVisibility);
    if (document.fonts && document.fonts.addEventListener) document.fonts.addEventListener('loadingdone', wake);

    // ---- start
    bgSpec = resolveBackground(p.background);
    if (!R) goCss(forceCss ? null : 'WebGL unavailable'); else resize(true);
    var ro = null;
    if ('ResizeObserver' in global && !p.fixed) { ro = new ResizeObserver(function () { resize(); }); ro.observe(stage); }
    global.addEventListener('resize', resize);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (!destroyed && (p.background == null || p.background === 'demo')) paintBackground(); });
    wake();  // LOCAL

    var api = {
      get webgl() { return !!R; },
      get fps() { return fps; },
      get mode() { return mode; },
      params: p,
      /** Change knobs live: lg.set({bend: 0.8, rim: false}). */
      set: function (o) { Object.assign(p, o); dirty = true; if ('light' in o) pointer.last = -1e9; wake(); },
      /** 'glass' or 'filter' (the plain white blur box, for a before/after). */
      setMode: function (m) { mode = m; dirty = true; wake(); stage.classList.toggle('lg-filter', m === 'filter'); },
      setBackground: function (b) { p.background = b; bgSpec = resolveBackground(b); scroll = 0; paintBackground(); },
      /** Put every dragged element back. */
      resetDrag: function () { stage.querySelectorAll('[data-drag]').forEach(function (el) { el.style.translate = ''; delete el.dataset.lgDx; delete el.dataset.lgDy; }); },
      refresh: function () { scan(); resize(true); },
      destroy: function () {
        destroyed = true;
        cancelAnimationFrame(raf); raf = 0;
        clearTimeout(idleTimer);  // LOCAL
        stage.removeEventListener('transitionrun', wake, true);
        stage.removeEventListener('animationstart', wake, true);
        stage.removeEventListener('scroll', wake, true);
        document.removeEventListener('visibilitychange', onVisibility);
        if (document.fonts && document.fonts.removeEventListener) document.fonts.removeEventListener('loadingdone', wake);
        if (sizeRo) sizeRo.disconnect();
        if (lostCanvas) lostCanvas.removeEventListener('webglcontextlost', onContextLost);
        mo.disconnect(); if (ro) ro.disconnect(); if (io) io.disconnect();
        global.removeEventListener('resize', resize);
        pointerTarget.removeEventListener('pointermove', onPointerMove);
        stage.removeEventListener('pointerleave', onPointerLeave);
        stage.removeEventListener('pointerdown', onDragStart);
        document.removeEventListener('click', onClickCapture, true);
        canvas.remove();
        stage.classList.remove('lg-stage', 'lg-css', 'lg-filter');
        // LOCAL: hand the context back now instead of waiting for GC (browsers cap live contexts).
        if (R) { var lose = R.gl.getExtension('WEBGL_lose_context'); if (lose) lose.loseContext(); R = null; }
      }
    };
    if (R) { lostCanvas = canvas; lostCanvas.addEventListener('webglcontextlost', onContextLost); }  // LOCAL
    return api;
  }

  // ---------------------------------------------------------------- Control helpers
  function addDrag(el, onMove, onUp) {
    // Pointer capture without setPointerCapture (works on any child): listen on window until release.
    return function start(e) {
      var id = e.pointerId;
      function move(ev) { if (ev.pointerId === id) onMove(ev); }
      function up(ev) {
        if (ev.pointerId !== id) return;
        global.removeEventListener('pointermove', move);
        global.removeEventListener('pointerup', up);
        global.removeEventListener('pointercancel', up);
        onUp(ev);
      }
      global.addEventListener('pointermove', move);
      global.addEventListener('pointerup', up);
      global.addEventListener('pointercancel', up);
    };
  }

  /**
   * Segmented control with a glass thumb that slides (and can be dragged) between segments.
   * Markup: <div class="lg-seg"><div class="lg-seg-thumb" data-glass></div>
   *           <button class="lg-seg-btn" aria-pressed="true">A</button><button class="lg-seg-btn">B</button></div>
   */
  function segmented(el, opts) {
    opts = opts || {};
    var thumb = el.querySelector('.lg-seg-thumb');
    var btns = Array.prototype.slice.call(el.querySelectorAll('.lg-seg-btn'));
    var n = btns.length;
    var idx = Math.max(0, btns.findIndex(function (b) { return b.getAttribute('aria-pressed') === 'true'; }));
    el.style.gridTemplateColumns = 'repeat(' + n + ', 1fr)';
    thumb.style.width = 'calc((100% - 8px) / ' + n + ')';
    function segW() { return (el.clientWidth - 8) / n; }
    function place() { thumb.style.translate = idx * segW() + 'px 0'; }
    function set(i, fire) {
      idx = i;
      btns.forEach(function (b, j) { b.setAttribute('aria-pressed', String(j === i)); });
      place();
      if (fire && opts.onChange) opts.onChange(i, btns[i]);
    }
    btns.forEach(function (b, i) { b.addEventListener('click', function (e) { if (e.detail === 0) set(i, true); }); });  // keyboard
    el.addEventListener('pointerdown', function (e) {
      if (e.button !== 0) return;
      var r = el.getBoundingClientRect(), w = segW(), x0 = e.clientX, moved = false;
      function pos(cx) { return Math.max(0, Math.min(w * (n - 1), cx - r.left - 4 - w / 2)); }
      addDrag(el, function (ev) {
        if (!moved && Math.abs(ev.clientX - x0) < 4) return;
        if (!moved) { moved = true; el.classList.add('lg-dragging'); }
        thumb.style.translate = pos(ev.clientX) + 'px 0';
      }, function (ev) {
        el.classList.remove('lg-dragging');
        set(Math.round(pos(ev.clientX) / w), true);
      })(e);
    });
    if ('ResizeObserver' in global) new ResizeObserver(place).observe(el);
    place();
    return { set: function (i) { set(i, false); }, get index() { return idx; } };
  }

  /**
   * Slider with a glass knob.
   * Markup: <div class="lg-slider"><div class="lg-slider-track"><span class="lg-slider-fill"></span>
   *           <div class="lg-knob" data-glass role="slider" tabindex="0" aria-label="Volume"></div></div></div>
   */
  function slider(el, opts) {
    opts = opts || {};
    var track = el.querySelector('.lg-slider-track'), fill = el.querySelector('.lg-slider-fill'), knob = el.querySelector('.lg-knob');
    var v = opts.value == null ? 50 : opts.value;
    knob.setAttribute('aria-valuemin', '0'); knob.setAttribute('aria-valuemax', '100');
    function place(fire) {
      knob.style.left = v + '%'; if (fill) fill.style.width = v + '%';
      knob.setAttribute('aria-valuenow', String(Math.round(v)));
      if (fire && opts.onInput) opts.onInput(v);
    }
    function from(cx) { var r = track.getBoundingClientRect(); return Math.max(0, Math.min(100, (cx - r.left) / r.width * 100)); }
    track.addEventListener('pointerdown', function (e) {
      if (e.button !== 0) return;
      e.preventDefault();
      el.classList.add('lg-dragging');
      v = from(e.clientX); place(true);
      addDrag(el, function (ev) { v = from(ev.clientX); place(true); }, function () { el.classList.remove('lg-dragging'); })(e);
    });
    knob.addEventListener('keydown', function (e) {
      var step = { ArrowRight: 5, ArrowUp: 5, ArrowLeft: -5, ArrowDown: -5, PageUp: 20, PageDown: -20 }[e.key];
      if (e.key === 'Home') v = 0; else if (e.key === 'End') v = 100;
      else if (step) v = Math.max(0, Math.min(100, v + step)); else return;
      e.preventDefault(); place(true);
    });
    place(false);
    return { set: function (x) { v = Math.max(0, Math.min(100, x)); place(false); }, get value() { return v; } };
  }

  global.LiquidGlass = {
    mount: mount, segmented: segmented, slider: slider, MAX: MAX, defaults: DEFAULTS,
    scenes: { demo: paintDemo, demoTileHeight: demoTileHeight, cover: cover }
  };
})(window);
