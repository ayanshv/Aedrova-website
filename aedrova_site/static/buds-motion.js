
(() => {
  if (!document.querySelector('.site-bud,.connected-bud,[data-bud-picker]')) return;
  const looks = ['builder','designer','marketing','finance','research','product'];
  const paletteColors = ["", "#F06472", "#55CCA3", "#AD76E3", "#35383D"];
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const atlas = new Image();
  const mounted = new Map();
  let timer;
  let palette = 0;
  let initialized = false;
  const baseColors = ['#3068CB', '#D1A2F8', '#FBBE43', '#C4CD89', '#A1D3E1', '#FA9584'];
  const customFrames = new Map();
  const smooth = (low, high, value) => {
    const t = Math.max(0, Math.min(1, (value - low) / (high - low)));
    return t * t * (3 - 2 * t);
  };
  function hsl(red, green, blue) {
    const max = Math.max(red, green, blue), min = Math.min(red, green, blue);
    const light = (max + min) / 2, delta = max - min;
    if (!delta) return [0, 0, light];
    const saturation = delta / (1 - Math.abs(2 * light - 1));
    const hue = max === red ? ((green - blue) / delta + 6) % 6
      : max === green ? (blue - red) / delta + 2 : (red - green) / delta + 4;
    return [hue / 6, saturation, light];
  }
  function rgb(hue, saturation, light) {
    const chroma = (1 - Math.abs(2 * light - 1)) * saturation;
    const x = chroma * (1 - Math.abs((hue * 6) % 2 - 1)), m = light - chroma / 2;
    const channels = [[chroma,x,0],[x,chroma,0],[0,chroma,x],
      [0,x,chroma],[x,0,chroma],[chroma,0,x]][Math.floor(hue * 6) % 6];
    return channels.map(value => (value + m) * 255);
  }
  const hexHsl = color => hsl(...[1,3,5].map(start => parseInt(color.slice(start,start+2),16)/255));
  function customFrame(index, color, closed) {
    const key = index + ':' + color + ':' + closed;
    if (customFrames.has(key)) return customFrames.get(key);
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 256;
    const context = canvas.getContext('2d');
    context.drawImage(atlas, index*256, Number(closed)*256, 256,256,0,0,256,256);
    const pixels = context.getImageData(0,0,256,256), data = pixels.data;
    const [baseHue,baseSat,baseLight] = hexHsl(baseColors[index]);
    const [targetHue,targetSat,targetLight] = hexHsl(color);
    const pivot = Math.max(.18,Math.min(.86,baseLight+(targetLight-baseLight)*.75));
    const rate = -Math.log1p(-targetSat*.995)/Math.max(.1,baseSat);
    for (let offset = 0; offset < data.length; offset += 4) {
      if (!data[offset+3]) continue;
      const [hue,saturation,light] = hsl(data[offset]/255,data[offset+1]/255,data[offset+2]/255);
      const distance = ((hue-baseHue+.5+1)%1)-.5;
      let strength = (1-smooth(.035,.08,Math.abs(distance)))
        *smooth(.035,.14,saturation)*smooth(.12,.32,light);
      if (index === 2) strength *= smooth(.6,.8,saturation);
      if (index === 4) strength *= smooth(.42,.52,light);
      if (strength <= 0) continue;
      const shaded = light <= baseLight ? light/baseLight*pivot
        : pivot+(light-baseLight)/(1-baseLight)*(1-pivot);
      const tint = rgb((targetHue+distance*.08+1)%1,
        Math.min(1,-Math.expm1(-rate*saturation)*1.08),
        Math.max(0,Math.min(1,.5+(shaded-.5)*1.12)));
      for (let channel=0;channel<3;channel++)
        data[offset+channel] += (tint[channel]-data[offset+channel])*strength;
    }
    context.putImageData(pixels,0,0);
    if (customFrames.size >= 48) customFrames.delete(customFrames.keys().next().value);
    customFrames.set(key,canvas);
    return canvas;
  }
  function mount() {
    document.querySelectorAll('.site-bud,.connected-bud').forEach((el) => {
      if (mounted.has(el)) return;
      const index = looks.findIndex(look => el.classList.contains('look-' + look));
      if (index < 0) return;
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 512;
      canvas.setAttribute('aria-hidden', 'true');
      canvas.style.cssText = 'width:100%;height:100%;display:block;pointer-events:none';
      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      el.append(canvas);
      el.style.backgroundImage = 'none';
      const row = {el, canvas, ctx, index, offset: mounted.size * .71, closed: null, palette: null};
      mounted.set(el, row);
      draw(row, false);
    });
  }
  function draw(row, closed) {
    const color = (row.el.dataset.budColor || '').toUpperCase();
    const configured = paletteColors.indexOf(color);
    const custom = configured < 0 && /^#[0-9A-F]{6}$/.test(color) && color !== '#4388F5'
      && color !== baseColors[row.index].toUpperCase();
    const selected = row.el.hasAttribute('data-bud-color') ? Math.max(0, configured) : palette;
    if (row.closed === closed && row.palette === selected) return;
    const {ctx, index} = row;
    const frame = 256;
    ctx.clearRect(0, 0, 512, 512);
    const source = custom ? customFrame(index, color, closed) : atlas;
    const frameRow = selected * 2 + Number(closed);
    ctx.drawImage(source, custom ? 0 : index * frame, custom ? 0 : frameRow * frame,
      frame, frame, 0, 0, 512, 512);
    row.palette = selected;
    row.closed = closed;
  }
  function schedule() {
    clearInterval(timer);
    mounted.forEach(row => { row.reveal?.cancel(); draw(row,false); });
    if (motion.matches || document.hidden) return;
    timer = setInterval(() => {
      const seconds = performance.now()/1000;
      mounted.forEach(row => {
        const rect = row.el.getBoundingClientRect();
        if (rect.bottom >= 0 && rect.top <= innerHeight) draw(row, (seconds+row.offset)%4.4 < .18);
      });
    }, 80);
  }
  function ready() {
    if (!atlas.complete || !atlas.naturalWidth) return;
    if (initialized) return;
    initialized = true;
    mount(); schedule();
    const picker = document.querySelector('[data-bud-picker]');
    if (picker) {
      const colors = document.createElement('div');
      colors.className = 'bud-colors';
      colors.setAttribute('role', 'group');
      colors.setAttribute('aria-label', 'Bud color');
      ['Original', 'Coral', 'Mint', 'Purple', 'Charcoal'].forEach((label, index) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = label;
        button.setAttribute('aria-pressed', String(index === palette));
        button.addEventListener('click', () => {
          if (palette === index) return;
          palette = index;
          colors.querySelectorAll('button').forEach((item, position) =>
            item.setAttribute('aria-pressed', String(position === palette)));
          let order = 0;
          mounted.forEach(row => {
            row.reveal?.cancel();
            draw(row, false);
            const rect = row.el.getBoundingClientRect();
            if (!motion.matches && rect.bottom > 0 && rect.top < innerHeight && row.canvas.animate) {
              row.reveal = row.canvas.animate(
                [{ transform: 'translateY(24px)', opacity: 0 },
                 { transform: 'translateY(0)', opacity: 1 }],
                { duration: 260, delay: order++ * 45, easing: 'cubic-bezier(.16,1,.3,1)',
                  fill: 'backwards' });
            }
          });
        });
        colors.append(button);
      });
      picker.after(colors);
    }
    new MutationObserver(() => { mount(); }).observe(document.body,{childList:true,subtree:true});
  };

  atlas.onload = ready;
  atlas.decoding = 'async';
  atlas.fetchPriority = 'low';
  atlas.onerror = () => {
    atlas.onerror = null;
    atlas.src = '/static/buds-variants.png?v=20261209-transparent-blink-v2';
  };
  atlas.src = '/static/buds-variants.webp?v=1';
  document.addEventListener('visibilitychange', schedule);
  motion.addEventListener('change', schedule);
})();
