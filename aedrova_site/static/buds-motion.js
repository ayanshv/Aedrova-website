
(() => {
  const looks = ['builder','designer','marketing','finance','research','product'];
  const paletteColors = ["", "#F06472", "#55CCA3", "#AD76E3", "#35383D"];
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const atlas = new Image();
  const mounted = new Map();
  let timer;
  let palette = 0;
  let initialized = false;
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
    const configured = paletteColors.indexOf((row.el.dataset.budColor || '').toUpperCase());
    const selected = row.el.hasAttribute('data-bud-color') ? Math.max(0, configured) : palette;
    if (row.closed === closed && row.palette === selected) return;
    const {ctx, index} = row;
    const frame = 256;
    ctx.clearRect(0, 0, 512, 512);
    const source = atlas;
    const frameRow = selected * 2 + Number(closed);
    ctx.drawImage(source, index * frame, frameRow * frame,
      frame, frame, 0, 0, 512, 512);
    row.palette = selected;
    row.closed = closed;
  }
  function schedule() {
    clearInterval(timer);
    mounted.forEach(row => draw(row,false));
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
          palette = index;
          colors.querySelectorAll('button').forEach((item, position) =>
            item.setAttribute('aria-pressed', String(position === palette)));
          mounted.forEach(row => draw(row, false));
        });
        colors.append(button);
      });
      picker.after(colors);
    }
    new MutationObserver(() => { mount(); }).observe(document.body,{childList:true,subtree:true});
  };

  atlas.onload = ready;
  atlas.src = '/static/buds-variants.png?v=20261209-exact';
  document.addEventListener('visibilitychange', schedule);
  motion.addEventListener('change', schedule);
})();
