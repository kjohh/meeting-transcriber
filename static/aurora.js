/* The look both windows share: palettes and the soft gradients drawn with
   WebGL. No library; one full-window triangle and one fragment shader. */
const Aurora = (() => {
const PALETTES = {
  mist: ['#b3f0db', '#b8defc', '#d6ccfc', '#fcd4e8', '#ffe6cc'],
  peach: ['#ffdcc2', '#ffe9c9', '#fbc9d6', '#f6cdf0', '#fff0d6'],
  sea: ['#b5efe6', '#b2e0fb', '#bccffb', '#c9e2ff', '#d9f6ec'],
  lilac: ['#cfdcfd', '#dccffc', '#e9cbf8', '#fbd2ea', '#d3e8fd'],
  pearl: ['#e3eeec', '#e4eaf2', '#eae6f0', '#f3e9ea', '#f4efe6'],
  mono: ['#c9ccd1', '#eceded', '#b3b7be', '#f6f6f7', '#d6d8dc'],
};
const rgb = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255);
let target = PALETTES.mist.map(rgb), now = target;

/* Colours of the CSS (--g1…5, and the speaker labels) change by transition;
   those of the shader by mix() below. */
function palette(name) {
  const c = PALETTES[name] || PALETTES.mist, css = document.documentElement.style;
  target = c.map(rgb);
  c.forEach((h, i) => css.setProperty('--g' + (i + 1), `color-mix(in srgb,${h} 78%,#fff)`));
  for (const [k, v] of [['--me', '#2b2e35'], ['--mei', '#fff'], ['--them', '#dfe1e5'], ['--themi', '#2b2e35']])
    name === 'mono' ? css.setProperty(k, v) : css.removeProperty(k);
}
const mix = dt => { now = now.map((v, i) => v.map((x, j) => x + (target[i][j] - x) * Math.min(1, dt * 3))); };

/* bar: 0 the window's background, 1 the recorder strip, 2 the player's wave. */
const VERTEX = 'attribute vec2 p;varying vec2 u;void main(){u=p*.5+.5;gl_Position=vec4(p,0,1);}';
const FRAGMENT = `precision highp float;varying vec2 u;uniform vec2 r;uniform float t,bar,who,glow,grow,px,tall,base,up;uniform vec3 a,c0,c1,c2,c3,c4;uniform vec2 seg;
float H(vec2 p){p=fract(p*vec2(123.34,345.45));p+=dot(p,p+34.345);return fract(p.x*p.y);}
float N(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*f*(f*(f*6.-15.)+10.);return mix(mix(H(i),H(i+vec2(1,0)),f.x),mix(H(i+vec2(0,1)),H(i+vec2(1,1)),f.x),f.y);}
vec3 G(vec2 p,float w){vec2 q=p+.55*vec2(N(p*1.1+vec2(sin(t*.13),cos(t*.11))*1.3)-.5,N(p*1.1+9.+vec2(cos(t*.12),sin(t*.10))*1.3)-.5);
 float x=smoothstep(0.,1.,N(q*1.25+vec2(sin(t*.09),3.))),y=smoothstep(0.,1.,N(q*1.1+vec2(5.,cos(t*.08))));
 vec3 mint=c0,sky=c1,lilac=c2,pink=c3,peach=c4;
 return mix(mix(mix(mint,sky,x),mix(sky,peach,x*x),y*.7),mix(mix(lilac,pink,x),mix(sky,lilac,x),y),w);}
void main(){
 if(bar<.5){vec2 p=vec2(u.x*r.x/r.y,u.y);vec3 c=G(p*1.15,smoothstep(.1,.95,u.x+.5*(N(p*1.2+t*.02)-.5)));float m=.50+.34*N(p*1.6+vec2(sin(t*.1),cos(t*.09)))+.22*glow;m*=mix(.45,1.,smoothstep(0.,.75,u.y));gl_FragColor=vec4(mix(vec3(1.),c,clamp(m,0.,1.)),1.);return;}
 if(bar<1.5){vec2 p=u*r/px;float cy=base,mid=.5*(seg.x+seg.y),hw=max(.5*(seg.y-seg.x),1.),X=(p.x-mid)/(hw+34.),Y=(p.y-cy)/tall;
  /* 霧：離文字範圍越遠越淡，用高斯往外散，沒有任何邊界 */
  float br=1.+.10*(N(vec2(p.x*.010,t*.35))-.5)+.05*sin(t*.9),lv0=(a.x+a.y+a.z)/3.,rad=(27.+9.*lv0)*br*mix(.45,1.,grow);
  float d=length(vec2((p.x-clamp(p.x,seg.x,seg.y))*.72,(p.y-clamp(p.y,cy,cy+up))/tall)),fog=mix(.66,.84,smoothstep(0.,120.,up))*exp(-d*d/(rad*rad))*grow;
  float e=exp(-pow(abs(X),4.)*2.2),W=0.;vec3 C=vec3(0.);
  for(int i=0;i<3;i++){float k=float(i),lv=i==0?a.x:(i==1?a.y:a.z);
   float w=sin(X*(3.0+k*1.9)+k*2.)*cos(t*(1.1+k*.45)+k*2.)+.5*sin(X*(5.4+k*2.3)-k)*sin(t*(1.5+k*.5)+k)+.5*(N(vec2(X*2.4+k*7.,t*.5))-.5);
   float o=e*lv*(25.-4.*k)*w,h=17.+e*lv*13.,q=(Y-o)/h,g=exp(-q*q)*e*smoothstep(.05,.42,lv)*(.62-.10*k)*grow;
   C+=G(vec2(X*.9+k*1.7,Y*.008+k),clamp(who+(k-1.)*.2+X*.12,0.,1.))*g;W+=g;}
  vec3 q=C/max(W,1e-4);q=clamp(mix(vec3(dot(q,vec3(.333))),q,1.5),0.,1.);float wa=1.-exp(-W*1.2);
  vec3 f=mix(vec3(1.),G(vec2(X*.8,t*.02),who),.38);float al=1.-(1.-fog)*(1.-wa);vec3 col=mix(f,q,wa/max(wa+fog*(1.-wa),1e-4));
  al=clamp(al+(H(p+fract(t))-.5)/200.*step(.004,al),0.,1.);gl_FragColor=vec4(col*al,al);return;}
 float x=u.x*2.-1.,y=u.y*2.-1.,A=0.;vec3 c=vec3(0.);float env=pow(max(0.,1.-x*x),1.4);
 for(int i=0;i<3;i++){float k=float(i),lv=i==0?a.x:(i==1?a.y:a.z);
  float w=sin(x*(3.1+k*2.3)+k*1.9)*cos(t*(1.15+k*.5)+k*2.)+.55*sin(x*(5.7+k*2.9)-k)*sin(t*(1.6+k*.6)+k)+.35*(N(vec2(x*2.6+k*7.,t*.55))-.5)*2.;
  float fl=N(vec2(x*2.2+k*5.,t*.5)),h=.10+env*(.05+lv*(.26-.04*k))*(.6+.8*fl),mid=env*(.02+lv*(.50-.08*k))*w;
  float d=abs(y-mid)/h,g=exp(-d*d*1.25)*smoothstep(0.,.55,env)*.92*smoothstep(.05,.4,lv);
  c+=G(vec2(x*.9+k*1.7,y*.5+k),clamp(who+(k-1.)*.2+x*.12,0.,1.))*g;A+=g;}
 vec3 q=c/max(A,.001);q=mix(vec3(dot(q,vec3(.333))),q,1.45);float al=(1.-exp(-A*1.35))*.9*(1.-smoothstep(.66,.98,abs(y)));gl_FragColor=vec4(clamp(q,0.,1.)*al,al);}`;

function canvas(kind) {
  const c = document.createElement('canvas');
  const g = c.getContext('webgl', {premultipliedAlpha: true, alpha: true, antialias: false, powerPreference: 'low-power'});
  if (!g) return {c, draw() {}};      // no WebGL: the page still works, without the colours
  let u;
  function build() {
    const part = (type, src) => {
      const o = g.createShader(type);
      g.shaderSource(o, src);
      g.compileShader(o);
      if (!g.getShaderParameter(o, g.COMPILE_STATUS) && !g.isContextLost()) console.error(g.getShaderInfoLog(o));
      return o;
    };
    const p = g.createProgram();
    g.attachShader(p, part(g.VERTEX_SHADER, VERTEX));
    g.attachShader(p, part(g.FRAGMENT_SHADER, FRAGMENT));
    g.linkProgram(p);
    g.useProgram(p);
    g.bindBuffer(g.ARRAY_BUFFER, g.createBuffer());
    g.bufferData(g.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), g.STATIC_DRAW);
    const at = g.getAttribLocation(p, 'p');
    g.enableVertexAttribArray(at);
    g.vertexAttribPointer(at, 2, g.FLOAT, false, 0, 0);
    u = Object.fromEntries(['r', 't', 'bar', 'who', 'glow', 'a', 'grow', 'px', 'tall', 'base', 'up', 'seg', 'c0', 'c1', 'c2', 'c3', 'c4']
      .map(n => [n, g.getUniformLocation(p, n)]));
  }
  build();
  c.addEventListener('webglcontextlost', e => e.preventDefault());
  c.addEventListener('webglcontextrestored', build);
  return {c, draw({t, scale, bands = [0, 0, 0], who = 0, glow = 0, grow = 1, tall = 1, base = 0, up = 0, seg = [0, 1]}) {
    const w = Math.round(c.clientWidth * scale), h = Math.round(c.clientHeight * scale);
    if (!w || !h || g.isContextLost()) return;
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    g.viewport(0, 0, w, h);
    g.uniform2f(u.r, w, h);
    g.uniform1f(u.t, t);
    g.uniform1f(u.bar, kind);
    g.uniform1f(u.who, who);
    g.uniform1f(u.glow, glow);
    g.uniform3f(u.a, ...bands);
    g.uniform1f(u.grow, grow);
    g.uniform1f(u.px, scale);
    g.uniform1f(u.tall, tall);
    g.uniform1f(u.base, base);
    g.uniform1f(u.up, up);
    g.uniform2f(u.seg, ...seg);
    now.forEach((v, i) => g.uniform3f(u['c' + i], ...v));
    g.drawArrays(g.TRIANGLES, 0, 3);
  }};
}

/* Follows the 10 values a second from the microphone and the system audio,
   quick to rise and slow to fall. */
function voice() {
  const v = {bands: [0, 0, 0], who: 0, level: 0, want: [0, 0, 0], side: 0, at: 0,
    hear(d) { v.want = d.bands; v.at = performance.now(); if (Math.max(...d.bands) > .15) v.side = d.who === 'sys' ? 1 : 0; },
    step(dt) {
      if (performance.now() - v.at > 400) v.want = [0, 0, 0];     // paused or stopped
      v.bands = v.bands.map((x, i) => {
        const goal = Math.max([.05, .04, .03][i], v.want[i]);
        return x + (goal - x) * Math.min(1, dt * (goal > x ? 11 + i * 4 : 4 + i));
      });
      v.level = (v.bands[0] + v.bands[1] + v.bands[2]) / 3;
      v.who += (v.side - v.who) * Math.min(1, dt * 2.6);
    }};
  return v;
}
return {PALETTES, palette, mix, canvas, voice, still: matchMedia('(prefers-reduced-motion:reduce)')};
})();
