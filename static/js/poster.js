// Vent Games loading screen: the poster in layers (water in WebGL, Lami + doves on top, spray).
// Positions are in the poster's own 1624 x 2296 pixels.
(() => {
  const gate = document.getElementById('gate'), stage = document.getElementById('poster');
  const q = s => stage.querySelector(s);
  const bg = q('.pb'), lami = q('.pl'), d1 = q('.d1'), d2 = q('.d2'), top = q('.pt'), bottom = q('.pu'), water = q('.pw'), spray = q('.ps');
  const mask = new Image(); mask.src = '/static/images/poster-water.png';
  const loaded = img => img.decode().catch(() => {});
  const still = matchMedia('(prefers-reduced-motion:reduce)').matches;
  const ready = Promise.race([Promise.all([bg, lami, d1, d2, top, bottom, mask].map(loaded)), new Promise(r => setTimeout(r, 6000))]);
  window.posterReady = ready;

  function initGL() {
    const gl = water.getContext('webgl', { antialias: false });
    if (!gl) return null;                                   // no WebGL: the still background shows instead
    const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
    const pg = gl.createProgram();
    gl.attachShader(pg, sh(gl.VERTEX_SHADER, 'attribute vec2 p;varying vec2 v;void main(){v=vec2(p.x+1.,1.-p.y)*.5;gl_Position=vec4(p,0,1);}'));
    gl.attachShader(pg, sh(gl.FRAGMENT_SHADER, `precision mediump float;varying vec2 v;uniform sampler2D img,msk;uniform float t;
      void main(){
        float m=texture2D(msk,v).r;
        vec2 o=vec2(.006*sin(v.y*70.-t*2.6+v.x*9.), .006*sin(v.x*22.+t*3.4)+.003*sin(v.x*51.+t*5.2))*m;
        vec3 c=texture2D(img,v+o).rgb;
        float lum=dot(c,vec3(.3,.6,.1));
        c+=m*(.07*smoothstep(.55,.9,lum)*sin(v.x*120.+v.y*60.+t*8.) + .05*pow(max(0.,sin(v.x*30.+v.y*110.+t*6.)),8.));
        vec2 r=(v-vec2(.5,.5))*vec2(1.,1.414);
        float sky=step(.8,c.r)*step(.55,c.g)*step(c.b,.6)*smoothstep(.37,.45,v.y)*(1.-smoothstep(.56,.64,v.y));
        c+=sky*.045*sin(atan(r.y,r.x)*16.+t*.9);
        gl_FragColor=vec4(c,1.);
      }`));
    gl.linkProgram(pg);
    if (!gl.getProgramParameter(pg, gl.LINK_STATUS)) return null;
    gl.useProgram(pg);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
    const p = gl.getAttribLocation(pg, 'p'); gl.enableVertexAttribArray(p); gl.vertexAttribPointer(p, 2, gl.FLOAT, false, 0, 0);
    [bg, mask].forEach((img, i) => {
      gl.activeTexture(gl.TEXTURE0 + i); gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, img);
      gl.uniform1i(gl.getUniformLocation(pg, i ? 'msk' : 'img'), i);
    });
    const ut = gl.getUniformLocation(pg, 't');
    return t => { gl.viewport(0, 0, water.width, water.height); gl.uniform1f(ut, t); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4); };
  }

  ready.then(() => {
    stage.classList.add('on'); gate.classList.add('on');
    if (still) return;
    let drawWater = null; try { drawWater = initGL(); } catch (e) {}
    if (!drawWater) water.remove();
    const cx = spray.getContext('2d');
    const feet = [[640, 1590], [1100, 1690]], drops = [];
    let start = null, last = 0;
    function frame(now) {
      if (gate.classList.contains('hidden')) return;          // hub is open: stop drawing
      if (start === null) start = last = now;
      const t = (now - start) / 1000, dt = Math.min(.05, (now - last) / 1000); last = now;
      const w = stage.clientWidth, k = w / 1624, dpr = Math.min(2, devicePixelRatio || 1);
      for (const c of [water, spray]) {
        const W = Math.round(w * dpr), H = Math.round(w * 2296 / 1624 * dpr);
        if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
      }
      if (drawWater) drawWater(t);

      // Lami rides in from the left with a hop, then carves on the wave
      const p = Math.min(1, t / 1.2), e = 1 - Math.pow(1 - p, 3);
      const x = -1250 * (1 - e) + 38 * Math.sin(t * 1.5) * e;
      const y = -130 * Math.sin(p * Math.PI) + 20 * Math.sin(t * 3.0) * e;
      const rot = 9 * (1 - e) + (3.6 * Math.sin(t * 1.5 + 1.2) + 1.1 * Math.sin(t * 3.0)) * e;
      lami.style.transform = `translate(${x * k}px,${y * k}px) rotate(${rot}deg)`;
      d1.style.transform = `translate(${14 * k * Math.sin(t * .9)}px,${12 * k * Math.sin(t * 2.1)}px) scaleY(${1 + .07 * Math.sin(t * 9)})`;
      d2.style.transform = `translate(${26 * k * Math.sin(t * .7)}px,${16 * k * Math.sin(t * 2.4 + 1)}px) scaleY(${1 + .09 * Math.sin(t * 10 + 2)})`;

      // spray thrown back from his sandals
      for (const [fx, fy] of feet) for (let i = 0; i < 2; i++) drops.push({
        x: fx + x + (Math.random() - .5) * 110, y: fy + y + Math.random() * 25,
        vx: -180 - Math.random() * 480, vy: -90 - Math.random() * 330, r: 2 + Math.random() * 6, a: 0, life: .35 + Math.random() * .45 });
      cx.setTransform(k * dpr, 0, 0, k * dpr, 0, 0); cx.clearRect(0, 0, 1624, 2296); cx.fillStyle = '#fff';
      for (let i = drops.length - 1; i >= 0; i--) {
        const d = drops[i]; d.a += dt;
        if (d.a > d.life) { drops.splice(i, 1); continue; }
        d.vy += 1100 * dt; d.x += d.vx * dt; d.y += d.vy * dt;
        cx.globalAlpha = .85 * (1 - d.a / d.life); cx.beginPath(); cx.arc(d.x, d.y, d.r, 0, 6.283); cx.fill();
      }
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  });
})();
